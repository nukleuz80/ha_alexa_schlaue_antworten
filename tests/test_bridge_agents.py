"""Tests for the fixed agents of the Ubuntu-side Claude bridge."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

TOOL_DIR = Path(__file__).parent.parent / "tools" / "claude_bridge"
BRIDGE_FILE = TOOL_DIR / "bridge.py"


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load bridge.py with agents.json and state in a temporary directory."""
    spec = importlib.util.spec_from_file_location("claude_bridge_agents", BRIDGE_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"agents": [
        {"name": "brainstorm"}, {"name": "analyse", "model": "sonnet"},
        {"name": "alexa"}, {"name": "Böse Name"}, {"name": "brainstorm"},
    ]}), encoding="utf-8")
    monkeypatch.setattr(module, "AGENTS_FILE", agents)
    monkeypatch.setattr(module, "AGENT_STATE_DIR", tmp_path / "agents")
    monkeypatch.setattr(module, "MAIN_ID_FILE", tmp_path / "session_id")
    monkeypatch.setattr(module, "CLAUDE_SESSIONS_DIR", tmp_path / "sessions")
    return module


def test_fixed_agents_are_valid_and_unique(bridge: ModuleType) -> None:
    """Bad names, duplicates and the main session are left out."""
    assert bridge.fixed_agents() == ["brainstorm", "analyse"]


def test_missing_agents_file_means_none(
    bridge: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "AGENTS_FILE", tmp_path / "fehlt.json")
    assert bridge.fixed_agents() == []
    (tmp_path / "kaputt.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(bridge, "AGENTS_FILE", tmp_path / "kaputt.json")
    assert bridge.fixed_agents() == []


def test_each_agent_has_its_own_socket(bridge: ModuleType) -> None:
    assert bridge.socket_of("alexa") == bridge.MAIN_SOCKET
    assert bridge.socket_of("brainstorm") == "agent-brainstorm"
    assert bridge.socket_of("einkauf") == bridge.VOICE_SOCKET


def test_agents_are_known_and_listed(bridge: ModuleType, tmp_path: Path) -> None:
    """Agents come right after alexa; their id comes from the state folder."""
    state = {"active": "alexa", "sessions": {"zz": {"id": "x"}}}
    assert bridge.session_names(state) == ["alexa", "brainstorm", "analyse", "zz"]
    assert bridge.known(state, "analyse")
    assert not bridge.known(state, "fremd")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "analyse.id").write_text("abc\n", encoding="utf-8")
    assert bridge.claude_id(state, "analyse") == "abc"


def test_prune_keeps_a_switch_to_an_agent(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "running", lambda name: False)
    state = {"active": "brainstorm", "sessions": {}}
    bridge.prune(state)
    assert state["active"] == "brainstorm"
    state["active"] = "weg"
    bridge.prune(state)
    assert state["active"] == "alexa"


def test_shipped_agents_have_roles() -> None:
    """Every agent in the shipped agents.json has a role file."""
    shipped = json.loads((TOOL_DIR / "agents.json").read_text(encoding="utf-8"))
    for agent in shipped["agents"]:
        assert (TOOL_DIR / "agents" / f"{agent['name']}.md").is_file()
        settings = agent.get("settings")
        if settings:
            assert (TOOL_DIR / settings).is_file()


def test_running_agent_wins_after_clear(
    bridge: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/clear gives a new session id: found by Remote Control name, file follows."""
    import os

    (tmp_path / "agents").mkdir()
    id_file = tmp_path / "agents" / "brainstorm.id"
    id_file.write_text("alt-id\n", encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "1.json").write_text(json.dumps(
        {"pid": os.getpid(), "sessionId": "neu-id"}
    ), encoding="utf-8")
    monkeypatch.setattr(bridge, "_remote_control_name", lambda pid: "brainstorm")
    assert bridge.claude_id({"sessions": {}}, "brainstorm") == "neu-id"
    assert id_file.read_text(encoding="utf-8").strip() == "neu-id"


def test_stored_id_without_running_process(
    bridge: ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "analyse.id").write_text("gespeichert\n", encoding="utf-8")
    assert bridge.claude_id({"sessions": {}}, "analyse") == "gespeichert"


def test_slash_command_is_typed_once_without_pending(
    bridge: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """command: true types /compact once, unprefixed, and waits for no answer."""
    monkeypatch.setattr(bridge, "PENDING_DIR", tmp_path / "pending")
    monkeypatch.setattr(bridge.time, "sleep", lambda _s: None)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        bridge, "tmux", lambda *args, **_kw: keys.append(args) or None
    )
    monkeypatch.setattr(bridge, "_pane", lambda _name: "")
    # After /clear the screen is empty: no input line holds the command
    monkeypatch.setattr(bridge, "_input_lines", lambda _name: [])
    payload = {
        "text": "/compact", "reply_url": "http://127.0.0.1:8123/x",
        "source": bridge.SOURCE_CHAT, "command": True,
    }
    prompt = bridge.Handler._prompt_of(payload)
    assert prompt is not None and prompt.command and prompt.text == "/compact"
    assert bridge.deliver("brainstorm", "id", prompt)
    typed = [k for k in keys if "-l" in k]
    assert len(typed) == 1 and typed[0][-1] == "/compact"
    assert sum(k[-1] == "Enter" for k in keys) == 1
    assert not (tmp_path / "pending").exists()


def test_second_enter_only_while_command_waits(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge.time, "sleep", lambda _s: None)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        bridge, "tmux", lambda *args, **_kw: keys.append(args) or None
    )
    monkeypatch.setattr(bridge, "_pane", lambda _name: "")
    monkeypatch.setattr(bridge, "_input_lines", lambda _name: ["❯ /compact"])
    bridge.type_command("brainstorm", "/compact")
    assert sum(k[-1] == "Enter" for k in keys) == 2


def test_command_flag_needs_a_slash_command(bridge: ModuleType) -> None:
    """Without a real slash command the flag is ignored (normal chat prompt)."""
    base = {"reply_url": "http://127.0.0.1:8123/x", "source": bridge.SOURCE_CHAT}
    prompt = bridge.Handler._prompt_of({**base, "text": "hallo du", "command": True})
    assert prompt is not None and not prompt.command
    assert prompt.text.startswith(bridge.CHAT_PREFIX)
    prompt = bridge.Handler._prompt_of({**base, "text": "/compact", "command": "1"})
    assert prompt is not None and not prompt.command
