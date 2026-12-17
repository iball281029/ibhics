"""GPT account quota transitions use safe errors and one notification per cycle."""

import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_settings
from fastapi import HTTPException
from test_ai_license import envelope, settings_at

from ibhics.ai.codex_preview import AI_PASS_EXPIRED, AI_QUOTA_EXHAUSTED, CodexLocalPreview
from ibhics.ai.common import ChatIn
from ibhics.manager.assistant import Assistant
from ibhics.manager.events import CATALOG
from ibhics.manager.fixes import explain

signing_keys = test_settings.signing_keys
env = test_settings.env


@pytest.fixture
def cli(monkeypatch):
    outcomes = []
    real_popen = subprocess.Popen

    class Process:
        def __init__(self, command, **options):
            assert options["stderr"] == subprocess.PIPE
            self.command = command
            self.returncode, self.error = outcomes.pop(0)

        def communicate(self, text, timeout):
            if self.returncode == 0:
                answer = Path(self.command[self.command.index("--output-last-message") + 1])
                answer.write_text("Ready again", encoding="utf-8")
            return None, self.error

    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda command, **options: (
            Process(command, **options)
            if command[0] == "/stub/codex"
            else real_popen(command, **options)
        ),
    )
    monkeypatch.setattr("ibhics.ai.codex_preview.shutil.which", lambda name: "/stub/codex")
    return outcomes


def test_quota_cycle_status_and_notifications(tmp_path, cli):
    settings = settings_at(tmp_path)
    settings.upload_license(envelope())
    assistant = Assistant(settings)
    events = []
    assistant.event = lambda *args, **kwargs: events.append(args)
    assert assistant.status()["quota_exhausted"] is False
    assert assistant.status()["quota_exhausted_at"] is None
    body = ChatIn(message="Help")
    cli.extend([(1, "workspace is out of credits secret=do-not-expose")] * 2)
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            assistant.ask(body, {})
        assert error.value.status_code == 429
        assert error.value.detail == AI_QUOTA_EXHAUSTED
        assert "do-not-expose" not in str(error.value)
        status = assistant.status()
        assert status["quota_exhausted"] is True
        assert status["available"] is True  # allow a retry after the account resets
        assert datetime.fromisoformat(status["quota_exhausted_at"]).tzinfo is not None
    assert [event[0] for event in events] == ["ai.quota_exhausted"]
    first_at = status["quota_exhausted_at"]
    cli.extend([(0, ""), (0, ""), (1, "usage limit")])
    assert assistant.ask(body, {})["reply"] == "Ready again"
    assert assistant.status()["quota_exhausted"] is False
    assert assistant.status()["quota_exhausted_at"] is None
    assistant.ask(body, {})
    assert [event[0] for event in events] == ["ai.quota_exhausted", "ai.quota_restored"]
    with pytest.raises(HTTPException):
        assistant.ask(body, {})
    assert events[-1][0] == "ai.quota_exhausted"
    assert assistant.status()["quota_exhausted_at"] != first_at
    assert events[-1][2] != events[0][2]
    assert "do-not-expose" not in str(events)


@pytest.mark.parametrize(
    "marker",
    [
        "out of credits",
        "usage limit",
        "insufficient_quota",
        "quota",
        "rate limit",
        "429",
        "too many requests",
    ],
)
def test_quota_markers_without_notification_owner(tmp_path, cli, marker):
    adapter = CodexLocalPreview(tmp_path, enabled=True, codex_home=tmp_path)
    cli.append((1, marker.upper()))
    with pytest.raises(HTTPException) as error:
        adapter.chat({"message": "Help"})
    assert (error.value.status_code, error.value.detail) == (429, AI_QUOTA_EXHAUSTED)
    assert adapter.quota_exhausted
    assert not adapter.auth_failed


def test_auth_takes_precedence_over_quota(tmp_path, cli):
    events = []
    adapter = CodexLocalPreview(
        tmp_path,
        enabled=True,
        codex_home=tmp_path,
        owner=SimpleNamespace(event=lambda *args: events.append(args)),
    )
    cli.append((1, "401 unauthorized; quota secret=do-not-expose"))
    with pytest.raises(HTTPException) as error:
        adapter.chat({"message": "Help"})
    assert (error.value.status_code, error.value.detail) == (503, AI_PASS_EXPIRED)
    assert adapter.auth_failed and not adapter.quota_exhausted
    assert [event[0] for event in events] == ["ai.unavailable"]


def test_quota_guidance_and_catalog():
    for text in (AI_QUOTA_EXHAUSTED, "AI_QUOTA_EXHAUSTED"):
        help = explain(text)
        assert help["code"] == "ai_quota"
        assert help["th"]["title"] == "บัญชี GPT ของน้อง ib ใช้โควตาหมดแล้ว"
    assert CATALOG["ai.quota_exhausted"]["level"] == "warning"
    assert CATALOG["ai.quota_restored"]["level"] == "info"
    assert CATALOG["ai.quota_exhausted"]["in_app"] is True


def test_installed_assistant_uses_manager_notifications(env):
    client = env[0]
    assistant = client.app.state.assistant
    assert assistant.event == client.app.state.notifications.event
