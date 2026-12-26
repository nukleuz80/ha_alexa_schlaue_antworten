"""Tests for the transcript history of the Ubuntu-side Claude bridge."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

BRIDGE_FILE = Path(__file__).parent.parent / "tools" / "claude_bridge" / "bridge.py"
SESSION = "12345678-1234-1234-1234-123456789abc"


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load bridge.py with its Claude folder in a temporary directory."""
    spec = importlib.util.spec_from_file_location("claude_bridge_tool", BRIDGE_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "CLAUDE_PROJECTS_DIR", tmp_path)
    return module


def _write(tmp_path: Path, entries: list[dict]) -> None:
    folder = tmp_path / "-mnt-ha-config"
    folder.mkdir()
    (folder / f"{SESSION}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
    )


def test_history_keeps_only_what_was_said(bridge: ModuleType, tmp_path: Path) -> None:
    """Tool calls, meta entries and reminders are left out; blocks merge."""
    _write(
        tmp_path,
        [
            {"type": "user", "timestamp": "t1", "message": {"content": (
                "[Alexa · Küche] Licht an<system-reminder>geheim</system-reminder>")}},
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            {"type": "user", "message": {"content": "<command-name>/clear</command-name>"}},
            {"type": "assistant", "timestamp": "t2", "message": {"id": "m1", "content": [
                {"type": "text", "text": "Mache ich."},
                {"type": "tool_use", "name": "Bash", "input": {}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "content": "ok"}]}},
            {"type": "assistant", "timestamp": "t3", "message": {"id": "m1", "content": [
                {"type": "text", "text": "Licht ist an."}]}},
            {"type": "summary", "summary": "x"},
        ],
    )
    history = bridge.session_history(SESSION, 60)
    assert history == [
        {"role": "user", "text": "[Alexa · Küche] Licht an", "time": "t1"},
        {"role": "assistant", "text": "Mache ich.\n\nLicht ist an.", "time": "t2"},
    ]
    assert bridge.session_history(SESSION, 1) == history[-1:]


def test_history_rejects_unknown_or_bad_ids(bridge: ModuleType, tmp_path: Path) -> None:
    """Only real session ids are looked up; path tricks find nothing."""
    assert bridge.session_history("../../etc/passwd", 10) is None
    assert bridge.session_history(SESSION, 10) is None


def test_history_shows_pictures(
    bridge: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only tool pictures show, each as its own message of the agent."""
    saved: list[str] = []

    class Images:
        @staticmethod
        def save_base64(data: str) -> str:
            saved.append(data)
            return f"/local/x/{data}.jpg"

        @staticmethod
        def markdown(url: str | None) -> str:
            return f"![Bild]({url})" if url else ""

    monkeypatch.setattr(bridge, "_IMAGES", [Images])
    image = lambda data: {  # noqa: E731
        "type": "image", "source": {"type": "base64", "data": data},
    }
    _write(
        tmp_path,
        [
            {"type": "user", "timestamp": "t1", "message": {"content": [
                {"type": "text", "text": "Schau mal"}, image("a")]}},
            {"type": "assistant", "timestamp": "t2", "message": {"id": "m1", "content": [
                {"type": "text", "text": "Ich sehe nach."},
                {"type": "tool_use", "name": "Read", "input": {}}]}},
            {"type": "user", "timestamp": "t3", "message": {"content": [
                {"type": "tool_result", "content": [image("b")]}]}},
        ],
    )
    history = bridge.session_history(SESSION, 60)
    assert history == [
        {"role": "user", "text": "Schau mal", "time": "t1"},
        {"role": "assistant", "text": "Ich sehe nach.", "time": "t2"},
        {"role": "assistant", "text": "![Bild](/local/x/b.jpg)", "time": "t3"},
    ]
    assert saved == ["b"]  # the user's own picture is never saved


def test_history_without_picture_helper_is_unchanged(
    bridge: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "_IMAGES", [None])
    _write(tmp_path, [{"type": "user", "timestamp": "t", "message": {"content": [
        {"type": "text", "text": "Hi"},
        {"type": "image", "source": {"type": "base64", "data": "a"}}]}}])
    assert bridge.session_history(SESSION, 5) == [
        {"role": "user", "text": "Hi", "time": "t"}
    ]


def test_history_shows_published_artifact_as_link(
    bridge: ModuleType, tmp_path: Path
) -> None:
    """A published artifact becomes its own message with a markdown link."""
    result = json.dumps({
        "history": ["v1"], "seq": 2, "title": "Mein [Plan]",
        "url": "https://claude.ai/artifact/AbC123",
    })
    other = json.dumps({"title": "x", "url": "https://claude.ai/artifact/Zzz"})
    use = lambda tid, name: {  # noqa: E731
        "type": "assistant", "timestamp": "2026-12-26T10:00:00Z",
        "message": {"id": tid, "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": {}}]},
    }
    res = lambda tid, text: {  # noqa: E731
        "type": "user", "timestamp": "2026-12-26T10:00:05Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                 "content": [{"type": "text", "text": text}]}]},
    }
    _write(tmp_path, [
        use("t1", "mcp__claude-artifacts__edit_version"), res("t1", result),
        use("t2", "mcp__claude-artifacts__read_artifact"), res("t2", other),
    ])
    messages = bridge.session_history(SESSION, 10)
    assert messages == [{
        "role": "assistant", "text": "[📄 Mein Plan](https://claude.ai/artifact/AbC123)",
        "time": "2026-12-26T10:00:05Z",
    }]
