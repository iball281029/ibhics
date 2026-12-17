"""Failure causes are observable without exposing CLI output or chat content."""

import json
import logging
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_settings
from fastapi import HTTPException
from pydantic import ValidationError
from test_ai_license import envelope, settings_at

from ibhics.ai.codex_preview import (
    AI_PASS_EXPIRED,
    AI_QUOTA_EXHAUSTED,
    FAILURE_MESSAGES,
    CodexLocalPreview,
)
from ibhics.ai.common import ChatIn
from ibhics.manager.assistant import Assistant
from ibhics.manager.events import CATALOG
from ibhics.manager.fixes import explain

signing_keys = test_settings.signing_keys

UNAVAILABLE = "AI service is unavailable. Check connectivity or contact Support."
SECRET = "sk-proj-FAKE_PRIVATE_TOKEN_12345678901234567890"
QUESTION = "my private question 839293"


@pytest.fixture
def runner(monkeypatch):
    outcomes = []
    real_popen = subprocess.Popen

    class Process:
        pid = 123456
        returncode = None

        def __init__(self, command, **options):
            # Only license-backed runs may be inspected; local previews discard stderr.
            self.discarded = "CODEX_HOME" not in options["env"]
            assert options["stderr"] == (subprocess.DEVNULL if self.discarded else subprocess.PIPE)
            outcome = outcomes.pop(0)
            if isinstance(outcome, OSError):
                raise outcome
            self.rc, self.error, self.reply = outcome
            self.answer = Path(command[command.index("--output-last-message") + 1])

        def communicate(self, text=None, timeout=None):
            if self.rc == "timeout":
                self.rc = -15
                raise subprocess.TimeoutExpired("codex", timeout)
            self.returncode = self.rc
            if self.reply is not None:
                self.answer.write_text(self.reply)
            return None, None if self.discarded else self.error

    monkeypatch.setattr(
        "ibhics.ai.codex_preview.subprocess.Popen",
        lambda command, **options: (
            Process(command, **options)
            if command[0] == "/stub/codex"
            else real_popen(command, **options)
        ),
    )
    monkeypatch.setattr("ibhics.ai.codex_preview.os.killpg", lambda *args: None)
    monkeypatch.setattr("ibhics.ai.codex_preview.shutil.which", lambda _: "/stub/codex")
    return outcomes


def adapter_at(tmp_path, **kwargs):
    events = []
    adapter = CodexLocalPreview(
        tmp_path,
        enabled=True,
        codex_home=tmp_path,
        daily_limit=100,
        owner=SimpleNamespace(event=lambda *args: events.append(args)),
        **kwargs,
    )
    return adapter, events


@pytest.mark.parametrize(
    "outcome,reason,status,message",
    [
        (("timeout", "", None), "timeout", 503, UNAVAILABLE),
        ((1, "refresh token expired", None), "auth_expired", 503, AI_PASS_EXPIRED),
        ((403, "", None), "auth_expired", 503, AI_PASS_EXPIRED),
        ((1, "request timed out", None), "timeout", 503, UNAVAILABLE),
        ((1, "codex: command not found", None), "binary_missing", 503, UNAVAILABLE),
        ((502, "", None), "network", 503, UNAVAILABLE),
        ((1, "out of credits", None), "quota_exhausted", 429, AI_QUOTA_EXHAUSTED),
        ((429, "", None), "quota_exhausted", 429, AI_QUOTA_EXHAUSTED),
        *[
            ((1, marker, None), "network", 503, UNAVAILABLE)
            for marker in (
                "DNS lookup failed",
                "connection refused",
                "TLS handshake failed",
                "502 Bad Gateway",
                "503 unavailable",
                "504 gateway timeout",
                "stream disconnected",
                "failed to lookup address",
                "certificate verify failed",
            )
        ],
        (FileNotFoundError("/home/private/codex"), "binary_missing", 503, UNAVAILABLE),
        ((0, "", None), "no_answer", 503, UNAVAILABLE),
        ((0, "", "  \n"), "no_answer", 503, UNAVAILABLE),
        ((2, "unknown error", None), "cli_error", 503, UNAVAILABLE),
    ],
)
def test_failure_reasons(tmp_path, runner, caplog, outcome, reason, status, message):
    adapter, events = adapter_at(tmp_path)
    runner.append(outcome)
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as error:
        adapter.chat({"message": QUESTION})
    assert (error.value.status_code, error.value.detail) == (status, message)
    failure = adapter.last_failure
    assert failure["reason"] == reason
    assert failure["message"] == FAILURE_MESSAGES[reason]
    assert datetime.fromisoformat(failure["at"]).tzinfo
    records = [r for r in caplog.records if r.name == "ibhics.ai.codex_preview"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert f"reason={reason}" in records[0].message
    assert "returncode=" in records[0].message and "elapsed_seconds=" in records[0].message
    assert "\n" not in records[0].message
    assert events[0][0] == (
        "ai.quota_exhausted" if reason == "quota_exhausted" else "ai.unavailable"
    )


def test_failure_transitions_and_quota_do_not_duplicate(tmp_path, runner):
    adapter, events = adapter_at(tmp_path)
    runner.extend(
        [
            (1, "DNS failure", None),
            (1, "DNS failure", None),
            (1, "out of credits", None),
            (1, "out of credits", None),
            (1, "TLS failure", None),
            (0, "", "Ready"),
            (0, "", "Ready"),
            (1, "quota", None),
            (0, "", "Ready"),
            (1, "token expired", None),
            (0, "", "Ready"),
        ]
    )
    for _ in range(11):
        try:
            adapter.chat({"message": "Help"})
        except HTTPException:
            pass
    assert [e[0] for e in events] == [
        "ai.unavailable",
        "ai.quota_exhausted",
        "ai.unavailable",
        "ai.restored",
        "ai.quota_exhausted",
        "ai.quota_restored",
        "ai.unavailable",
        "ai.restored",
    ]
    assert adapter.last_failure is None
    assert not adapter.quota_exhausted and adapter.quota_exhausted_at is None
    assert not adapter.auth_failed


def test_logs_status_and_events_never_contain_cli_text(tmp_path, runner, caplog):
    settings = settings_at(tmp_path)
    settings.upload_license(envelope())
    assistant = Assistant(settings)
    events = []
    assistant.event = lambda *args: events.append(args)
    assert assistant.status()["last_failure"] is None
    stderr = (
        f"TLS failed: {QUESTION} Bearer {SECRET} secret=privatepass "
        "user@private.example https://private.example/?token=privatequery "
        "/Users/private/.codex /home/private/.codex " + "z" * 100 + "\n" + QUESTION
    )
    runner.extend([(1, stderr, None), (1, stderr, None), (0, "", "Recovered")])
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            with pytest.raises(HTTPException):
                assistant.ask(ChatIn(message=QUESTION), {})
    status = assistant.status()
    assert status["last_failure"]["reason"] == "network"
    observed = caplog.text + json.dumps(status) + str(events)
    for private in (
        SECRET,
        QUESTION,
        "privatepass",
        "privatequery",
        "private.example",
        "/Users/",
        "/home/",
        "z" * 100,
    ):
        assert private not in observed
    assert len(caplog.records) == 2
    assert len(events) == 1
    assert "detail=tls" in caplog.text
    assistant.ask(ChatIn(message="Retry"), {})
    assert assistant.status()["last_failure"] is None
    assert events[-1][0] == "ai.restored"


def test_validation_daily_usage_and_busy_are_not_failures(tmp_path, runner, caplog):
    adapter, events = adapter_at(tmp_path)
    with pytest.raises(ValidationError):
        adapter.chat({"message": ""})
    adapter.lock.acquire()
    try:
        with pytest.raises(HTTPException) as error:
            adapter.chat({"message": "Help"})
        assert error.value.status_code == 429
    finally:
        adapter.lock.release()
    adapter.daily_limit = 0
    with pytest.raises(HTTPException) as error:
        adapter.chat({"message": "Help"})
    assert error.value.detail == "Daily AI allowance reached. Contact Support."
    assert not caplog.records and not events and adapter.last_failure is None
    assert not runner


def test_missing_binary_and_disabled_preview(tmp_path, caplog):
    adapter, events = adapter_at(tmp_path)
    adapter.binary = None
    with pytest.raises(HTTPException) as error:
        adapter.chat({"message": "Help"})
    assert error.value.detail == "Contact Support to provision the AI service."
    assert adapter.last_failure["reason"] == "binary_missing"
    assert events[0][0] == "ai.unavailable"
    adapter.enabled = False
    caplog.clear()
    with pytest.raises(HTTPException):
        adapter.chat({"message": "Help"})
    assert not caplog.records and len(events) == 1


def test_unlicensed_preview_preserves_http_errors(tmp_path, runner, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    adapter = CodexLocalPreview(tmp_path, enabled=True, binary="/stub/codex")
    runner.append((1, "unauthorized", None))
    with pytest.raises(HTTPException) as error:
        adapter.chat({"message": "Help"})
    assert error.value.detail == UNAVAILABLE
    assert adapter.last_failure["reason"] == "cli_error"


def test_catalog_and_guidance():
    for event, level in (("ai.unavailable", "warning"), ("ai.restored", "info")):
        assert CATALOG[event]["level"] == level
        assert CATALOG[event]["in_app"] is True
        assert CATALOG[event]["email"] is False
    for text in [
        "ai.unavailable",
        *[m for r, m in FAILURE_MESSAGES.items() if r != "quota_exhausted"],
    ]:
        guidance = explain(text)
        assert guidance["code"] == "ai_unavailable"
        assert guidance["steps"] and guidance["th"]["steps"]


def test_warning_reaches_stderr_with_manager_uvicorn_logging():
    # The manager uses uvicorn's default logging; systemd captures inherited stderr.
    script = (
        "import logging; from uvicorn import Config; "
        "Config('unused:app').configure_logging(); "
        "logging.getLogger('ibhics.ai.codex_preview').warning('AI journal probe')"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0
    assert "AI journal probe" in result.stderr
    unit = Path("installer/systemd/ibhics-manager.service").read_text()
    assert "ibhics-manager" in unit
    assert "StandardError=null" not in unit


def test_auth_renewal_waits_for_answer_before_recovery(tmp_path, runner):
    settings = settings_at(tmp_path)
    settings.upload_license(envelope())
    assistant = Assistant(settings)
    events = []
    assistant.event = lambda *args: events.append(args)
    runner.append((1, "token expired", None))
    with pytest.raises(HTTPException):
        assistant.ask(ChatIn(message="Help"), {})
    failure = assistant.status()["last_failure"]
    assert not assistant.status()["available"]
    auth = tmp_path / "ai-codex" / "auth.json"
    stamp = auth.stat()
    os.utime(auth, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000))
    assert assistant.status()["available"]
    assert assistant.status()["last_failure"] == failure
    assert len(events) == 1
    runner.append((0, "", "Recovered"))
    assistant.ask(ChatIn(message="Retry"), {})
    assert assistant.status()["last_failure"] is None
    assert [event[0] for event in events] == ["ai.unavailable", "ai.restored"]


def test_failures_reach_alerts_and_unread_bell_without_email(tmp_path, runner):
    from ibhics.manager.notifications import Notifications

    alerts = Notifications(tmp_path / "alerts.json")
    alerts.configure({"host": "smtp.example"})
    deliveries = []
    # Any attempted email submission fails this test; no network is used.
    alerts.executor = SimpleNamespace(submit=lambda *args: deliveries.append(args))
    adapter = CodexLocalPreview(
        tmp_path,
        enabled=True,
        binary="/stub/codex",
        codex_home=tmp_path,
        owner=SimpleNamespace(event=alerts.event),
    )
    runner.extend([(1, "DNS failed", None), (1, "DNS failed", None), (0, "", "Ready")])
    for _ in range(2):
        with pytest.raises(HTTPException):
            adapter.chat({"message": "Help"})
    view = alerts.view()
    assert view["unread"] == 1
    assert view["events"][0]["event_id"] == "ai.unavailable"
    assert view["events"][0]["level"] == "warning"
    adapter.chat({"message": "Retry"})
    view = alerts.view()
    assert view["unread"] == 2
    assert view["events"][0]["event_id"] == "ai.restored"
    assert not deliveries
