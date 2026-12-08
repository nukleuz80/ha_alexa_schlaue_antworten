"""Tests for the Stop hook that posts answers back to Home Assistant."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import time
from types import ModuleType
from typing import Any

import pytest

HOOK_FILE = Path(__file__).parent.parent / "tools" / "claude_bridge" / "stop_hook.py"


@pytest.fixture
def hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load stop_hook.py with its state in a temporary directory."""
    spec = importlib.util.spec_from_file_location("claude_stop_hook", HOOK_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "PENDING_DIR", tmp_path)
    module.posted = []

    def _urlopen(request: Any, **_kwargs: Any) -> io.BytesIO:
        module.posted.append(json.loads(request.data))
        return io.BytesIO()

    monkeypatch.setattr(module.urllib.request, "urlopen", _urlopen)
    return module


def _entry(kind: str, text: str, offset: float = 1) -> dict:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))
    if kind == "queued":
        return {
            "type": "attachment", "timestamp": stamp,
            "attachment": {"type": "queued_command", "prompt": text},
        }
    content = [{"type": "text", "text": text}]
    return {"type": kind, "timestamp": stamp, "message": {"content": content}}


def _run(
    hook: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    entries: list[dict],
) -> list[str]:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    (tmp_path / "s1.chat.json").write_text(
        json.dumps({"reply_url": "http://127.0.0.1/x", "time": time.time()}),
        encoding="utf-8",
    )
    data = {"session_id": "s1", "transcript_path": str(transcript)}
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(data)))
    hook.main()
    return [body["text"] for body in hook.posted]


def test_queued_prompt_and_later_peer_message(
    hook: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt typed during a turn is found; a peer message ends nothing."""
    assert _run(hook, tmp_path, monkeypatch, [
        _entry("user", "in der App", -60),
        _entry("assistant", "vorher", -50),
        _entry("queued", "[HA-Chat] Stand?"),
        _entry("assistant", "erledigt"),
        _entry("user", "Another Claude session sent a message: x"),
        _entry("assistant", "ok"),
    ]) == ["erledigt\n\nok"]
    assert not (tmp_path / "s1.chat.json").exists()


@pytest.mark.parametrize("entries", [
    # only an older chat turn: the new prompt is still queued
    [_entry("user", "[HA-Chat] alt", -600), _entry("assistant", "alt", -590)],
    # typed in the app
    [_entry("user", "hallo"), _entry("assistant", "hi")],
    # interrupted, then something typed in the app
    [
        _entry("user", "[HA-Chat] los"),
        _entry("user", "[Request interrupted by user]"),
        _entry("user", "doch anders"),
        _entry("assistant", "gut"),
    ],
])
def test_other_turns_post_nothing(
    hook: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    entries: list[dict],
) -> None:
    assert _run(hook, tmp_path, monkeypatch, entries) == []
    assert (tmp_path / "s1.chat.json").exists()
