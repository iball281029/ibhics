"""Isolated local Codex adapter for previews and cluster-bound AI license passes."""

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException

from ..manager.events import publish
from .common import ChatIn, prompt_messages, redact
from .gateway import Usage

DISABLED = (
    "shell_tool",
    "unified_exec",
    "apps",
    "browser_use",
    "computer_use",
    "multi_agent",
    "multi_agent_v2",
    "code_mode_host",
    "view_image",
    "image_generation",
    "memories",
    "daemon_auto_start",
)


AI_PASS_EXPIRED = "The AI pass in this license has expired. Contact your vendor for a new license."

AI_QUOTA_EXHAUSTED = (
    "The GPT account for the AI assistant has run out of credits. "
    "It comes back when the account's allowance resets; contact your vendor if it persists."
)


logger = logging.getLogger(__name__)

FAILURE_MESSAGES = {
    "timeout": "AI assistant timed out. Retry shortly; check connectivity if it persists.",
    "auth_expired": "AI assistant authentication expired. Contact your vendor to renew access.",
    "quota_exhausted": AI_QUOTA_EXHAUSTED,
    "network": "AI assistant connection failed. Check DNS, network and TLS, then retry.",
    "binary_missing": (
        "AI assistant executable is unavailable. Contact Support to repair installation."
    ),
    "no_answer": "AI assistant returned no answer. Retry shortly or contact Support.",
    "cli_error": "AI assistant could not complete the request. Retry or contact Support.",
}

FAILURE_MARKERS = {
    "auth_expired": (
        "401",
        "unauthorized",
        "authentication",
        "not logged in",
        "please log in",
        "refresh_token",
        "refresh token",
        "token expired",
        "token has expired",
        "invalid token",
        "invalid_grant",
        "auth token",
        "login required",
    ),
    "quota_exhausted": (
        "out of credits",
        "usage limit",
        "insufficient_quota",
        "quota",
        "rate limit",
        "429",
        "too many requests",
    ),
    "timeout": ("request timed out", "operation timed out"),
    "binary_missing": ("codex: command not found", "codex: not found"),
    "network": (
        "dns",
        "connect",
        "tls",
        "ssl",
        "502",
        "503",
        "504",
        "stream disconnected",
        "stream closed",
        "stream interrupted",
        "name resolution",
        "network is unreachable",
        "failed to lookup",
        "certificate",
        "broken pipe",
        "unexpected eof",
        "error sending request",
        "failed to send request",
    ),
}


def classify_failure(returncode, error):
    # Only select fixed markers, never copy any part of the surrounding stderr line.
    # A CLI can echo prompts and arbitrary secrets even on a recognized error line.
    for reason, markers in FAILURE_MARKERS.items():
        if reason == "auth_expired" and returncode in (401, 403):
            return reason, ""
        if reason == "quota_exhausted" and returncode == 429:
            return reason, ""
        if reason == "network" and returncode in (502, 503, 504):
            return reason, ""
        for line in (error or "").lower().splitlines():
            for marker in markers:
                if marker in line:
                    detail = redact(marker)
                    detail = re.sub(r"[A-Za-z0-9_~+/=.-]{24,}", "[REDACTED]", detail)
                    return reason, detail[:200]
    return "cli_error", ""


class CodexLocalPreview:
    """Run tool-free Codex with a bounded quota and an optional explicit credential home."""

    def __init__(
        self,
        state_dir,
        *,
        enabled=False,
        binary=None,
        timeout=75,
        daily_limit=10,
        codex_home=None,
        owner=None,
    ):
        self.codex_home = Path(codex_home) if codex_home else None
        self.owner = owner
        self.quota_exhausted = False
        self.quota_exhausted_at = None
        self.auth_failed = False
        self.last_failure = None
        self.enabled = enabled
        self.binary = binary or shutil.which("codex")
        self.timeout, self.daily_limit = timeout, daily_limit
        self.usage = Usage(Path(state_dir) / "usage.sqlite")
        self.lock = threading.Lock()

    def _set_quota_exhausted(self, exhausted):
        if self.quota_exhausted == exhausted:
            return
        self.quota_exhausted = exhausted
        at = self.quota_exhausted_at
        if exhausted:
            at = self.quota_exhausted_at = datetime.now(UTC).isoformat()
        else:
            self.quota_exhausted_at = None
        publish(
            self.owner,
            "ai.quota_exhausted" if exhausted else "ai.quota_restored",
            AI_QUOTA_EXHAUSTED
            if exhausted
            else "The AI assistant's GPT account allowance is available again.",
            f"ai:quota:{at}",
        )

    def _failure(self, reason, started, returncode=None, detail=""):
        logger.warning(
            "AI request failed reason=%s returncode=%s elapsed_seconds=%.3f%s",
            reason,
            returncode,
            time.monotonic() - started,
            f" detail={detail}" if detail else "",
        )
        previous = self.last_failure
        if previous and previous["reason"] == reason:
            return
        at = datetime.now(UTC).isoformat()
        message = FAILURE_MESSAGES[reason]
        self.last_failure = {"reason": reason, "at": at, "message": message}
        if reason == "quota_exhausted":
            self._set_quota_exhausted(True)
        else:
            # A change of cause is not a recovery. Emit only the new failure event.
            self.quota_exhausted = False
            self.quota_exhausted_at = None
            publish(self.owner, "ai.unavailable", message, f"ai:unavailable:{at}")

    def _restored(self):
        previous = self.last_failure
        self.last_failure = None
        self.auth_failed = False
        if previous and previous["reason"] != "quota_exhausted":
            publish(
                self.owner,
                "ai.restored",
                "AI assistant is answering again.",
                f"ai:restored:{previous['at']}",
            )
        self._set_quota_exhausted(False)

    def configured(self):
        return bool(self.enabled and self.binary)

    def chat(self, payload):
        started = time.monotonic()
        if not self.configured():
            if self.enabled and not self.binary:
                self._failure("binary_missing", started)
            raise HTTPException(503, "Contact Support to provision the AI service.")
        if not self.lock.acquire(blocking=False):
            raise HTTPException(429, "A preview question is already running. Please wait.")
        process = None
        try:
            body = ChatIn.model_validate(
                {
                    key: payload[key]
                    for key in ("message", "history", "include_context", "language")
                    if key in payload
                }
            )
            # Keep history bounded for both local previews and license-backed requests.
            body.history = body.history[-4:]
            system, messages = prompt_messages(
                body, payload.get("snapshot", {}) if body.include_context else {}
            )
            # Make the selected language explicit in the CLI's user prompt too.
            # The UI locale must not inherit the operator account's usual language.
            language = "Thai" if body.language == "th" else "English"
            messages[-1]["content"] = (
                f"Reply in {language}, unless I explicitly request another language.\n"
                + messages[-1]["content"]
            )
            system += "\nKeep the answer under 250 words. Do not use any tools or read files."
            quota = self.usage.reserve("local-codex-preview", self.daily_limit)
            with tempfile.TemporaryDirectory(prefix="ibhics-codex-preview-") as directory:
                root = Path(directory)
                instructions, answer = root / "instructions.txt", root / "answer.txt"
                instructions.write_text(system, encoding="utf-8")
                instructions.chmod(0o600)
                command = [
                    self.binary,
                    "exec",
                    "--ignore-user-config",
                    "--ignore-rules",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--sandbox",
                    "read-only",
                ]
                for feature in DISABLED:
                    command += ["--disable", feature]
                for config in (
                    'web_search="disabled"',
                    'approval_policy="never"',
                    "project_doc_max_bytes=0",
                    'model_reasoning_effort="low"',
                    "model_instructions_file=" + json.dumps(str(instructions)),
                ):
                    command += ["-c", config]
                command += [
                    "--color",
                    "never",
                    "--cd",
                    str(root),
                    "--output-last-message",
                    str(answer),
                    "-",
                ]
                # Do not inherit the parent agent's thread identity or service API secrets.
                allowed = (
                    "PATH",
                    "HOME",
                    "LANG",
                    "LC_ALL",
                    "TMPDIR",
                    "CODEX_HOME",
                    "SSL_CERT_FILE",
                    "SSL_CERT_DIR",
                    "HTTPS_PROXY",
                    "HTTP_PROXY",
                    "NO_PROXY",
                )
                environment = {key: os.environ[key] for key in allowed if key in os.environ}
                if self.codex_home:
                    environment["CODEX_HOME"] = str(self.codex_home)
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE if self.codex_home else subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    cwd=root,
                    env=environment,
                    start_new_session=True,
                )
                try:
                    _, error = process.communicate(
                        json.dumps(messages, ensure_ascii=False), timeout=self.timeout
                    )
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.communicate()
                    self._failure("timeout", started, process.returncode)
                    raise HTTPException(
                        503, "AI service is unavailable. Check connectivity or contact Support."
                    ) from None
                if process.returncode != 0:
                    reason, detail = classify_failure(process.returncode, error)
                    self._failure(reason, started, process.returncode, detail)
                    # Preserve the existing public HTTP contract for licensed and preview use.
                    if self.codex_home and reason == "auth_expired":
                        self.auth_failed = True
                        raise HTTPException(503, AI_PASS_EXPIRED)
                    if self.codex_home and reason == "quota_exhausted":
                        raise HTTPException(429, AI_QUOTA_EXHAUSTED)
                    raise HTTPException(
                        503, "AI service is unavailable. Check connectivity or contact Support."
                    )
                if not answer.is_file():
                    self._failure("no_answer", started, process.returncode)
                    raise HTTPException(
                        503, "AI service is unavailable. Check connectivity or contact Support."
                    )
                reply = answer.read_text(encoding="utf-8").strip()
                if not reply:
                    self._failure("no_answer", started, process.returncode)
                    raise HTTPException(
                        503, "AI service is unavailable. Check connectivity or contact Support."
                    )
                self._restored()
                return {"reply": redact(reply[:12000]), "allowance": quota}
        except OSError as exc:
            self._failure("binary_missing", started, getattr(process, "returncode", None))
            raise HTTPException(
                503, "AI service is unavailable. Check connectivity or contact Support."
            ) from exc
        finally:
            self.lock.release()
