#!/usr/bin/env python3
"""Claude bridge for Schlaue Antworten.

Home Assistant posts spoken prompts and session commands here:

- POST /prompt    {text, reply_url[, session]}  type into the active (or named) session
- POST /sessions  {name, text?, reply_url?} start a voice session (and switch)

Prompts with "source": "ha_chat" come from the chat panel of Home Assistant
(agent_sessions): they get the prefix "[HA-Chat]", may be longer, never
switch the active voice session, and their answer goes to the address given
with that prompt, together with "reply_extra" (prompt id, reply token).
Sessions started for the chat are not ended when idle.
- POST /switch    {name}                    send following prompts there
- POST /end       {name}                    end a voice session
- GET  /sessions                            running sessions, the active one and
                                            the sessions the Claude app shows,
                                            plus open permission requests
- GET  /health

Permission requests (approvals): the PermissionRequest hook of a session
(permission_hook.py) posts the tool call to POST /approval and waits with
GET /approval?id=…&wait=… for the answer. Home Assistant sees the open
requests in GET /sessions and answers with POST /approval/decide
{id, behavior: allow|deny[, message]}. Without an answer in time the hook
gives up and Claude Code shows its normal permission prompt.

Fixed agents (agents.json, e.g. "brainstorm", "analyse") run all the time,
each in its own tmux socket "agent-<name>" (claude-agent@<name>.service).
They count as chat sessions for Home Assistant, are never ended by the
bridge and do not count against the chat session limit.

The main session "alexa" runs on tmux socket "alexa" (claude-alexa-session
.service). Voice sessions run on socket "alexa-x", one tmux session each, and
end after some idle time. The Stop hook of each session (stop_hook.py) posts
its answer back, using the pending file named after the Claude session id.

Only the standard library is used, so it runs with the system Python.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid

HOME = Path.home()
TOKEN_FILE = Path(
    os.environ.get("CLAUDE_ALEXA_TOKEN_FILE", HOME / ".config/claude-alexa/token")
)
STATE_DIR = Path(os.environ.get("CLAUDE_ALEXA_STATE", HOME / "claude-alexa/state"))
PENDING_DIR = STATE_DIR / "pending"
SESSIONS_FILE = STATE_DIR / "sessions.json"
MAIN_ID_FILE = STATE_DIR / "session_id"
VOICE_SCRIPT = HOME / "claude-alexa/run_voice_session.sh"
AGENTS_FILE = Path(
    os.environ.get("CLAUDE_ALEXA_AGENTS", HOME / "claude-alexa/agents.json")
)
AGENT_STATE_DIR = STATE_DIR / "agents"
AGENT_SOCKET_PREFIX = "agent-"
MAIN_SESSION = os.environ.get("CLAUDE_ALEXA_TMUX", "alexa")
MAIN_SOCKET = os.environ.get("CLAUDE_ALEXA_TMUX_SOCKET", "alexa")
VOICE_SOCKET = os.environ.get("CLAUDE_ALEXA_VOICE_SOCKET", "alexa-x")
BIND = os.environ.get("CLAUDE_ALEXA_BIND", "0.0.0.0")
PORT = int(os.environ.get("CLAUDE_ALEXA_PORT", "8765"))
MAX_VOICE_SESSIONS = int(os.environ.get("CLAUDE_ALEXA_MAX_SESSIONS", "3"))
IDLE_SECONDS = int(os.environ.get("CLAUDE_ALEXA_IDLE_SECONDS", str(2 * 3600)))
# Home Assistant's address (set by install.sh in ~/.config/claude-alexa/env)
# and this machine; nobody else may send prompts
ALLOWED_HOSTS = {
    host.strip()
    for host in os.environ.get("CLAUDE_ALEXA_ALLOWED", "127.0.0.1").split(",")
    if host.strip()
}
MAX_TEXT = 600
MAX_CHAT_TEXT = 4000
MAX_BODY = 32768
MAX_CHAT_SESSIONS = int(os.environ.get("CLAUDE_ALEXA_MAX_CHAT_SESSIONS", "3"))
# Seconds a freshly started session may run without its tmux session yet
START_GRACE = 90
SOURCE_CHAT = "ha_chat"
CHAT_PREFIX = "[HA-Chat]"
RE_EXTRA_VALUE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
# A Claude slash command such as /clear or /compact (sent with "command": true)
RE_COMMAND = re.compile(r"^/[a-z][a-z0-9:_-]{0,39}(\s.*)?$")
ENTER_ATTEMPTS = 4
READY_SECONDS = 60
RE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
# Claude Code keeps one file per running session here; a session that is
# connected to the Claude app (Remote Control) carries a bridgeSessionId
CLAUDE_SESSIONS_DIR = HOME / ".claude/sessions"
CLAUDE_PROJECTS_DIR = HOME / ".claude/projects"
APP_SESSION_URL = "https://claude.ai/code/"
RE_PROJECT_CHAR = re.compile(r"[^A-Za-z0-9]")
RE_SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RE_TAG_BLOCK = re.compile(r"<(system-reminder|local-command-caveat)>.*?</\1>", re.S)
HISTORY_TAIL_BYTES = 6 * 1024 * 1024
HISTORY_MAX_TEXT = 6000
HISTORY_DEFAULT = 60
HISTORY_MAX = 200

_LOGGER = logging.getLogger("claude-alexa-bridge")
_LOCK = threading.Lock()

# Open permission requests: id -> request (kept in memory only)
APPROVAL_TTL = 15 * 60
APPROVAL_MAX = 20
APPROVAL_WAIT_MAX = 30
RE_APPROVAL_ID = re.compile(r"^[0-9a-f]{32}$")
_APPROVALS: dict[str, dict] = {}
_APPROVAL_COND = threading.Condition()


def _summary(tool: str, tool_input: object) -> str:
    """Short, readable text of what a tool call wants to do."""
    if not isinstance(tool_input, dict):
        return ""
    for key in ("command", "file_path", "url", "pattern", "path", "prompt"):
        value = tool_input.get(key)
        if value:
            return clean_text(str(value), 300)
    try:
        return clean_text(json.dumps(tool_input, ensure_ascii=False), 300)
    except (TypeError, ValueError):
        return ""


def approvals_prune(now: float | None = None) -> None:
    """Drop requests that are answered and fetched, or too old (lock held)."""
    now = now or time.time()
    for key, item in list(_APPROVALS.items()):
        if now - item["created"] > APPROVAL_TTL or item.get("fetched"):
            del _APPROVALS[key]


def approval_add(payload: dict) -> str | None:
    """Store a new permission request; return its id."""
    session_id = str(payload.get("session_id") or "")
    tool = clean_text(str(payload.get("tool_name") or ""), 80)
    if not RE_SESSION_ID.match(session_id) or not tool:
        return None
    with _APPROVAL_COND:
        approvals_prune()
        if len(_APPROVALS) >= APPROVAL_MAX:
            return None
        key = uuid.uuid4().hex
        _APPROVALS[key] = {
            "id": key,
            "session_id": session_id,
            "tool": tool,
            "summary": _summary(tool, payload.get("tool_input")),
            "cwd": clean_text(str(payload.get("cwd") or ""), 200),
            "created": time.time(),
            "decision": None,
        }
    return key


def approval_decide(key: str, behavior: str, message: str = "") -> bool:
    """Answer an open request; False if it is unknown or answered."""
    if behavior not in ("allow", "deny"):
        return False
    with _APPROVAL_COND:
        item = _APPROVALS.get(key)
        if item is None or item["decision"] is not None:
            return False
        item["decision"] = {"behavior": behavior, "message": clean_text(message, 300)}
        _APPROVAL_COND.notify_all()
    return True


def approval_wait(key: str, wait: float) -> dict | None:
    """Wait up to wait seconds for the answer; KeyError if unknown."""
    deadline = time.time() + max(0.0, min(wait, APPROVAL_WAIT_MAX))
    with _APPROVAL_COND:
        while True:
            item = _APPROVALS[key]
            if item["decision"] is not None:
                item["fetched"] = True
                return item["decision"]
            left = deadline - time.time()
            if left <= 0:
                return None
            _APPROVAL_COND.wait(left)


def approval_cancel(key: str) -> None:
    """The hook gave up: forget the request."""
    with _APPROVAL_COND:
        _APPROVALS.pop(key, None)


def approvals_open(state: dict) -> list[dict]:
    """Unanswered requests, with the bridge name of their session."""
    names: dict[str, str] = {}
    for name in session_names(state):
        try:
            names[claude_id(state, name)] = name
        except (OSError, KeyError):
            continue
    with _APPROVAL_COND:
        approvals_prune()
        return [
            {
                "id": i["id"],
                "session_id": i["session_id"],
                "session": names.get(i["session_id"], ""),
                "tool": i["tool"],
                "summary": i["summary"],
                "created": i["created"],
            }
            for i in _APPROVALS.values()
            if i["decision"] is None
        ]


@dataclass
class Prompt:
    """A prompt to type and where its answer goes."""

    text: str
    reply_url: str
    chat: bool = False
    extra: dict[str, str] = field(default_factory=dict)
    # A slash command: typed once, no answer expected (no Stop hook after it)
    command: bool = False


def clean_text(text: str, limit: int = MAX_TEXT) -> str:
    """Return one line of printable text, so tmux types nothing unexpected."""
    printable = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(printable.split())[:limit]


def pending_file(session_id: str, chat: bool) -> Path:
    """Return the pending file of a session (chat and voice answers apart)."""
    return PENDING_DIR / (f"{session_id}.chat.json" if chat else f"{session_id}.json")


def tmux(socket: str, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    """Run tmux on one of the bridge's sockets."""
    return subprocess.run(
        ["tmux", "-L", socket, *args], capture_output=True, text=True, check=check
    )


def fixed_agents() -> list[str]:
    """Return the names of the fixed agents, in the order of agents.json."""
    try:
        raw = json.loads(AGENTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    agents = raw.get("agents") if isinstance(raw, dict) else None
    if not isinstance(agents, list):
        return []
    names = [
        str(agent.get("name") or "")
        for agent in agents
        if isinstance(agent, dict)
    ]
    return [
        name for name in dict.fromkeys(names)
        if RE_NAME.match(name) and name != MAIN_SESSION
    ]


def socket_of(name: str) -> str:
    """Return the tmux socket a session runs on."""
    if name == MAIN_SESSION:
        return MAIN_SOCKET
    if name in fixed_agents():
        return AGENT_SOCKET_PREFIX + name
    return VOICE_SOCKET


def running(name: str) -> bool:
    """Return whether the tmux session of a Claude session exists."""
    return tmux(socket_of(name), "has-session", "-t", f"={name}").returncode == 0


def _pane(name: str) -> str:
    return tmux(socket_of(name), "capture-pane", "-p", "-t", f"={name}:").stdout


def _input_lines(name: str) -> list[str]:
    return [line for line in _pane(name).splitlines() if line.lstrip().startswith("❯")]


def sent_count(name: str, text: str) -> int:
    """Return how often the prompt shows in the history (above the input)."""
    head = text[:30]
    return sum(head in line for line in _input_lines(name)[:-1])


def prompt_state(name: str, text: str, sent_before: int) -> str:
    """Return where the prompt is: "sent", "input" (unsent) or "lost".

    After sending, the prompt shows up once more in the history and an empty
    input line follows; while unsent, the last input line still holds its
    beginning. Typed right after a start, it can also vanish completely.
    """
    head = text[:30]
    lines = _input_lines(name)
    if lines and head in lines[-1]:
        return "input"
    if sum(head in line for line in lines[:-1]) > sent_before:
        return "sent"
    return "lost"


def wait_ready(name: str) -> bool:
    """Wait until Claude's input box is shown (after a start)."""
    deadline = time.time() + READY_SECONDS
    while time.time() < deadline:
        pane = _pane(name)
        if "auto mode" in pane or "bypass" in pane.lower():
            # The status line comes slightly before the input box takes keys
            time.sleep(2)
            return True
        time.sleep(1)
    return False


def close_dialogs(name: str) -> None:
    """Close a question Claude shows (e.g. hints after a start) with Esc.

    Typed text would otherwise go into the dialog and might pick an option.
    The folder trust question is left alone: Esc would end the session.
    """
    socket, target = socket_of(name), f"={name}:"
    for _attempt in range(3):
        pane = _pane(name)
        if "Enter to confirm" not in pane or "trust" in pane.lower():
            return
        _LOGGER.info("Closing a dialog in session %s", name)
        tmux(socket, "send-keys", "-t", target, "Escape")
        time.sleep(1.0)


def type_command(name: str, text: str) -> None:
    """Type a slash command once and press Enter.

    Unlike a prompt it is never typed again: after /clear the screen is empty,
    so prompt_state() would call it "lost", and /compact would run repeatedly.
    A second Enter only follows while the command still sits in the input line
    (the first one can go to the autocomplete menu).
    """
    socket, target = socket_of(name), f"={name}:"
    close_dialogs(name)
    tmux(socket, "send-keys", "-t", target, "-l", text, check=True)
    time.sleep(1.0)  # let the autocomplete menu show up first
    tmux(socket, "send-keys", "-t", target, "Enter", check=True)
    time.sleep(1.5)
    lines = _input_lines(name)
    if lines and text[:30] in lines[-1]:
        tmux(socket, "send-keys", "-t", target, "Enter", check=True)


def type_prompt(name: str, text: str) -> None:
    """Type the prompt into a Claude session and press Enter.

    Right after a (re)start the input box may swallow Enter, so it is pressed
    again while the prompt still sits there.
    """
    socket, target = socket_of(name), f"={name}:"
    close_dialogs(name)
    sent_before = sent_count(name, text)
    for _attempt in range(ENTER_ATTEMPTS):
        state = prompt_state(name, text, sent_before)
        if state == "lost":
            tmux(socket, "send-keys", "-t", target, "-l", text, check=True)
        # Give the input box a moment, otherwise Enter can arrive before the text
        time.sleep(0.5)
        tmux(socket, "send-keys", "-t", target, "Enter", check=True)
        time.sleep(1.5)
        if prompt_state(name, text, sent_before) == "sent":
            return
    _LOGGER.warning("The prompt may not have reached session %s", name)


def load_state() -> dict:
    """Return active session and voice sessions {name: {id, last}}."""
    try:
        state = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state.setdefault("active", MAIN_SESSION)
    state.setdefault("sessions", {})
    return state


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SESSIONS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(SESSIONS_FILE)


def prune(state: dict) -> None:
    """Forget voice sessions whose tmux session is gone."""
    now = time.time()
    for name, info in list(state["sessions"].items()):
        # A session that is still being started has no tmux session yet
        if now - float(info.get("created", 0)) < START_GRACE:
            continue
        if not running(name):
            del state["sessions"][name]
    if not known(state, state["active"]):
        state["active"] = MAIN_SESSION


def session_names(state: dict) -> list[str]:
    fixed = fixed_agents()
    others = sorted(n for n in state["sessions"] if n not in fixed)
    return [MAIN_SESSION, *fixed, *others]


def known(state: dict, name: str) -> bool:
    """Return whether prompts may go to this session."""
    return name == MAIN_SESSION or name in state["sessions"] or name in fixed_agents()


LIVE_IDS_SECONDS = 2.0
_LIVE_IDS: list = [0.0, {}]


def _remote_control_name(pid: int) -> str:
    """Return the name after --remote-control in a process's command line."""
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return ""
    for index, arg in enumerate(args[:-1]):
        if arg == b"--remote-control":
            return args[index + 1].decode("utf-8", "replace")
    return ""


def live_ids() -> dict[str, str]:
    """Remote Control name -> session id of the running Claude processes.

    /clear starts a new session id in the same process, so the id files can
    be stale; the process keeps its Remote Control name.
    """
    now = time.monotonic()
    if now - _LIVE_IDS[0] < LIVE_IDS_SECONDS:
        return _LIVE_IDS[1]
    ids: dict[str, str] = {}
    try:
        files = sorted(CLAUDE_SESSIONS_DIR.glob("*.json"))
    except OSError:
        files = []
    for file in files:
        try:
            info = json.loads(file.read_text(encoding="utf-8"))
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        session_id = str(info.get("sessionId") or "")
        if not session_id or not _alive(pid, info.get("procStart", "")):
            continue
        name = _remote_control_name(pid)
        if name:
            ids[name] = session_id
    _LIVE_IDS[0], _LIVE_IDS[1] = now, ids
    return ids


def _id_file(name: str) -> Path | None:
    if name == MAIN_SESSION:
        return MAIN_ID_FILE
    if name in fixed_agents():
        return AGENT_STATE_DIR / f"{name}.id"
    return None


def claude_id(state: dict, name: str) -> str:
    """Return the Claude session id of a session.

    A running process wins over the stored id (it changes with /clear); the
    id file then follows, so a restart resumes the current conversation.
    """
    live = live_ids().get(name, "")
    id_file = _id_file(name)
    if id_file is None:
        return live or state["sessions"][name]["id"]
    if live:
        try:
            stored = id_file.read_text(encoding="utf-8").strip()
        except OSError:
            stored = ""
        if stored != live:
            tmp = id_file.with_name(id_file.name + ".tmp")
            try:
                tmp.write_text(live + "\n", encoding="utf-8")
                tmp.replace(id_file)
                _LOGGER.info("Session %s: id %s -> %s", name, stored[:8], live[:8])
            except OSError as err:
                _LOGGER.warning("Session %s: id file not updated: %s", name, err)
        return live
    return id_file.read_text(encoding="utf-8").strip()


def write_pending(session_id: str, name: str, prompt: Prompt) -> None:
    """Remember where the next answer of a session goes (for stop_hook.py)."""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PENDING_DIR, 0o700)
    target = pending_file(session_id, prompt.chat)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps(
            {
                "reply_url": prompt.reply_url,
                "session": name,
                "prompt": prompt.text,
                "time": time.time(),
                "reply_extra": prompt.extra,
            }
        ),
        encoding="utf-8",
    )
    tmp.replace(target)


_TYPE_LOCK = threading.Lock()


def _deliver_logged(name: str, session_id: str, prompt: Prompt) -> None:
    """Type a prompt and log the outcome (runs in its own thread)."""
    with _TYPE_LOCK:  # one prompt at a time, or keystrokes would mix
        ok = deliver(name, session_id, prompt)
    if ok:
        _LOGGER.info("Prompt typed into session %s (%d chars)", name, len(prompt.text))
    else:
        _LOGGER.error("Could not type the prompt into session %s", name)


def deliver(name: str, session_id: str, prompt: Prompt) -> bool:
    """Note the reply address and type the prompt; False if tmux failed."""
    if prompt.command:
        # No Stop hook follows /clear or /compact, and /clear changes the id
        try:
            type_command(name, prompt.text)
        except subprocess.CalledProcessError as err:
            _LOGGER.error("tmux failed for %s: %s", name, err)
            return False
        return True
    write_pending(session_id, name, prompt)
    try:
        type_prompt(name, prompt.text)
    except subprocess.CalledProcessError as err:
        _LOGGER.error("tmux failed for %s: %s", name, err)
        pending_file(session_id, prompt.chat).unlink(missing_ok=True)
        return False
    return True


def start_voice_session(name: str, session_id: str, prompt: Prompt | None) -> None:
    """Start a voice session and type its first prompt once it is ready."""
    result = tmux(
        VOICE_SOCKET,
        "new-session", "-d", "-s", name, "-x", "220", "-y", "50",
        f"{VOICE_SCRIPT} {name} {session_id}",
    )
    if result.returncode != 0:
        _LOGGER.error("Could not start session %s: %s", name, result.stderr.strip())
        return
    if not wait_ready(name):
        _LOGGER.warning("Session %s did not get ready in time", name)
        return
    _LOGGER.info("Voice session %s started", name)
    if prompt is not None:
        with _TYPE_LOCK:
            deliver(name, session_id, prompt)


# sessionId -> [transcript offset, custom title, unused]
_TITLES: dict[str, list] = {}


def _alive(pid: int, proc_start: str) -> bool:
    """Return whether the process runs and is the one that wrote the file."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    # Fields after the process name; field 22 is the start time
    fields = stat.rsplit(")", 1)[-1].split()
    return not proc_start or (len(fields) > 19 and fields[19] == str(proc_start))


def _title(session_id: str, cwd: str) -> str:
    """Return the title set with /rename, else an empty string."""
    project = RE_PROJECT_CHAR.sub("-", cwd)
    path = CLAUDE_PROJECTS_DIR / project / f"{session_id}.jsonl"
    entry = _TITLES.setdefault(session_id, [0, "", ""])
    try:
        size = path.stat().st_size
        if size < entry[0]:
            entry[:] = [0, "", ""]
        with path.open("rb") as transcript:
            transcript.seek(entry[0])
            for raw in transcript:
                if not raw.endswith(b"\n"):
                    break  # still being written; read it next time
                entry[0] += len(raw)
                if b'"custom-title"' not in raw:
                    continue
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if line.get("type") == "custom-title":
                    entry[1] = str(line.get("customTitle") or "")
    except OSError:
        pass
    return entry[1]


def app_sessions(state: dict) -> list[dict]:
    """Return the sessions of this machine that the Claude app shows."""
    names: dict[str, str] = {}
    for name in session_names(state):
        try:
            names[claude_id(state, name)] = name
        except (OSError, KeyError):
            continue
    result: list[dict] = []
    try:
        files = sorted(CLAUDE_SESSIONS_DIR.glob("*.json"))
    except OSError:
        return result
    for file in files:
        try:
            info = json.loads(file.read_text(encoding="utf-8"))
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        app_id = str(info.get("bridgeSessionId") or "")
        session_id = str(info.get("sessionId") or "")
        if not app_id or not session_id or not _alive(pid, info.get("procStart", "")):
            continue
        cwd = str(info.get("cwd") or "")
        # Same order as the Claude app: /rename, Remote Control name, folder
        title = (
            _title(session_id, cwd)
            or names.get(session_id, "")
            or _remote_control_name(pid)
            or Path(cwd).name
            or session_id[:8]
        )
        result.append(
            {
                "id": session_id,
                "title": title,
                "url": APP_SESSION_URL + app_id,
                "cwd": cwd,
                "status": str(info.get("status") or "idle"),
                "started": float(info.get("startedAt") or 0) / 1000,
                "updated": float(info.get("updatedAt") or 0) / 1000,
                # Changes with every message: lets HA follow the chat live
                "changed": _transcript_stamp(session_id),
                "bridge": names.get(session_id, ""),
            }
        )
    for gone in set(_TITLES) - {s["id"] for s in result}:
        del _TITLES[gone]
    result.sort(key=lambda s: s["started"])
    return result


_TRANSCRIPTS: dict[str, Path] = {}


def _transcript_stamp(session_id: str) -> float:
    """Modification time of the session transcript, 0 if there is none."""
    path = _TRANSCRIPTS.get(session_id)
    if path is None or not path.exists():
        path = next(CLAUDE_PROJECTS_DIR.glob(f"*/{session_id}.jsonl"), None)
        if path is None:
            return 0.0
        _TRANSCRIPTS[session_id] = path
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _history_text(content: object, role: str) -> str:
    """Return the readable text of a transcript message, else an empty string."""
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        # Tool calls and tool results are left out; only what was said counts
        parts = [
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
    else:
        return ""
    text = RE_TAG_BLOCK.sub("", "\n\n".join(parts)).strip()
    if role == "user" and text.startswith("<"):
        return ""  # slash commands, command output, hook notes
    if len(text) > HISTORY_MAX_TEXT:
        text = text[:HISTORY_MAX_TEXT].rstrip() + " …"
    return text


AGENT_IMAGES_REPO = Path(
    os.environ.get("CLAUDE_ALEXA_IMAGES_REPO", "/mnt/ha_config/ha_ai_code_sessions_repo")
)
HA_CONFIG_DIR = Path(os.environ.get("CLAUDE_ALEXA_HA_CONFIG", "/mnt/ha_config"))
_IMAGES: list = []  # [module or None], loaded once on first use


def _image_module() -> Any:
    """Return the Agent Sessions image helper, None if it is not available."""
    if not _IMAGES:
        module = None
        try:
            if str(AGENT_IMAGES_REPO) not in sys.path:
                sys.path.insert(0, str(AGENT_IMAGES_REPO))
            from tools import agent_images as module  # noqa: PLC0415

            module.set_ha_config(HA_CONFIG_DIR)
        except Exception as err:  # noqa: BLE001 - pictures are optional
            _LOGGER.warning("Pictures in the history are off: %s", err)
            module = None
        _IMAGES.append(module)
    return _IMAGES[0]


def _tool_images(content: object) -> list[dict]:
    """Return the images that tools delivered (inside tool results)."""
    found: list[dict] = []
    if not isinstance(content, list):
        return found
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        inner = block.get("content")
        if isinstance(inner, list):
            found.extend(
                item for item in inner
                if isinstance(item, dict) and item.get("type") == "image"
            )
    return found


def _image_markdown(content: object) -> str:
    """Save the pictures tools delivered and return them as markdown lines."""
    blocks = _tool_images(content)
    module = _image_module() if blocks else None
    if module is None:
        return ""
    lines = []
    for block in blocks:
        source = block.get("source")
        if not isinstance(source, dict) or source.get("type") != "base64":
            continue
        try:
            markdown = module.markdown(module.save_base64(str(source.get("data") or "")))
        except Exception as err:  # noqa: BLE001 - one bad picture must not hide the rest
            _LOGGER.warning("Picture in the history skipped: %s", err)
            continue
        if markdown:
            lines.append(markdown)
    return "\n\n".join(lines)


ARTIFACT_TOOLS = ("publish_version", "edit_version", "publish_files")
RE_ARTIFACT_URL = re.compile(r"^https://claude\.ai/artifact/[A-Za-z0-9_-]+$")


def _artifact_links(content: object, tools: dict[str, str]) -> list[str]:
    """Return markdown links of artifacts that a tool result published."""
    links: list[str] = []
    if not isinstance(content, list):
        return links
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        inner = block.get("content")
        texts = [inner] if isinstance(inner, str) else [
            item.get("text") for item in inner or []
            if isinstance(item, dict) and item.get("type") == "text"
        ] if isinstance(inner, list) else []
        for text in texts:
            if not isinstance(text, str) or not text.lstrip().startswith("{"):
                continue
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            url = str(data.get("url") or "")
            known = tools.get(str(block.get("tool_use_id") or "")) in ARTIFACT_TOOLS
            # Same shape as a publish result, if the tool call was cut off
            looks_published = "history" in data and "seq" in data
            if not RE_ARTIFACT_URL.match(url) or not (known or looks_published):
                continue
            title = re.sub(r"[\[\]]", "", str(data.get("title") or "Artefakt"))
            title = " ".join(title.split())
            links.append(f"[📄 {title or 'Artefakt'}]({url})")
    return links


def session_history(session_id: str, limit: int) -> list[dict] | None:
    """Return the last messages of a Claude session from its transcript.

    None means the transcript was not found. Only the tail of the file is
    read, so very long sessions stay cheap.
    """
    if not RE_SESSION_ID.match(session_id):
        return None
    try:
        path = next(CLAUDE_PROJECTS_DIR.glob(f"*/{session_id}.jsonl"))
        size = path.stat().st_size
        with path.open("rb") as transcript:
            transcript.seek(max(0, size - HISTORY_TAIL_BYTES))
            raw = transcript.read()
    except (OSError, StopIteration):
        return None
    lines = raw.split(b"\n")
    if size > HISTORY_TAIL_BYTES:
        lines = lines[1:]  # the first line is cut
    messages: list[dict] = []
    index: dict[str, int] = {}
    tools: dict[str, str] = {}  # tool call id -> short tool name
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        role = entry.get("type")
        if role not in ("user", "assistant") or entry.get("isMeta"):
            continue
        if entry.get("isCompactSummary") or entry.get("isSidechain"):
            continue
        message = entry.get("message") or {}
        text = _history_text(message.get("content"), role)
        if role == "assistant" and isinstance(message.get("content"), list):
            for block in message["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tools[str(block.get("id") or "")] = str(
                        block.get("name") or ""
                    ).rsplit("__", 1)[-1]
        if role == "user":
            for link in _artifact_links(message.get("content"), tools):
                messages.append(
                    {"role": "assistant", "text": link,
                     "time": str(entry.get("timestamp") or "")}
                )
        pictures = _image_markdown(message.get("content")) if role == "user" else ""
        if pictures:
            # A picture of a tool (screenshot, a PNG that was read) is its own
            # message of the agent, at the place where the tool delivered it
            messages.append(
                {"role": "assistant", "text": pictures,
                 "time": str(entry.get("timestamp") or "")}
            )
        # Pictures the user sent themselves are not shown
        if not text:
            continue
        stamp = str(entry.get("timestamp") or "")
        # An answer is written block by block under one message id
        msg_id = str(message.get("id") or "") if role == "assistant" else ""
        if msg_id and msg_id in index:
            messages[index[msg_id]]["text"] += "\n\n" + text
            continue
        if msg_id:
            index[msg_id] = len(messages)
        messages.append({"role": role, "text": text, "time": stamp})
    return messages[-limit:]


def end_voice_session(name: str) -> None:
    tmux(VOICE_SOCKET, "kill-session", "-t", f"={name}")


def idle_reaper() -> None:
    """End voice sessions nobody sent a prompt to for a long time."""
    while True:
        time.sleep(300)
        with _LOCK:
            state = load_state()
            now = time.time()
            for name, info in list(state["sessions"].items()):
                if info.get("chat"):
                    continue  # chat sessions stay until they are ended
                if now - float(info.get("last", now)) > IDLE_SECONDS:
                    _LOGGER.info("Ending idle voice session %s", name)
                    end_voice_session(name)
            prune(state)
            save_state(state)


class Handler(BaseHTTPRequestHandler):
    """Serve the bridge API."""

    server_version = "ClaudeAlexaBridge/2"

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        return self.client_address[0] in ALLOWED_HOSTS

    def _authorized(self) -> bool:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        given = self.headers.get("Authorization", "")
        return bool(token) and hmac.compare_digest(given, f"Bearer {token}")

    def _gate(self) -> bool:
        """Reply with an error and return False unless the caller may talk."""
        if not self._allowed():
            self._reply(403, {"error": "forbidden"})
            return False
        if self.path != "/health" and not self._authorized():
            _LOGGER.warning("Rejected a request with a wrong token")
            self._reply(401, {"error": "unauthorized"})
            return False
        return True

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            return None
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _prompt_of(payload: dict) -> Prompt | None:
        """Return the prompt, or None if text or reply address are not valid."""
        chat = payload.get("source") == SOURCE_CHAT
        text = clean_text(
            str(payload.get("text") or ""), MAX_CHAT_TEXT if chat else MAX_TEXT
        )
        reply_url = str(payload.get("reply_url") or "")
        parsed = urlparse(reply_url)
        # The answer only ever goes back to Home Assistant itself
        if (
            len(text) < 2
            or parsed.scheme not in ("http", "https")
            or parsed.hostname not in ALLOWED_HOSTS
        ):
            return None
        if payload.get("command") is True and RE_COMMAND.match(text):
            # Typed as it is: a prefix would turn the command into a prompt
            return Prompt(text, reply_url, chat, command=True)
        extra: dict[str, str] = {}
        if chat:
            if not text.startswith(CHAT_PREFIX):
                text = f"{CHAT_PREFIX} {text}"
            raw_extra = payload.get("reply_extra")
            if isinstance(raw_extra, dict):
                extra = {
                    str(key): str(value)
                    for key, value in raw_extra.items()
                    if key in ("prompt_id", "reply_token")
                    and RE_EXTRA_VALUE.match(str(value))
                }
        return Prompt(text, reply_url, chat, extra)

    def do_GET(self) -> None:  # noqa: N802
        if not self._gate():
            return
        if self.path == "/health":
            self._reply(200, {"session": running(MAIN_SESSION)})
        elif urlparse(self.path).path == "/history":
            query = parse_qs(urlparse(self.path).query)
            session_id = (query.get("id") or [""])[0]
            try:
                limit = int((query.get("limit") or [HISTORY_DEFAULT])[0])
            except ValueError:
                limit = HISTORY_DEFAULT
            limit = max(1, min(HISTORY_MAX, limit))
            history = session_history(session_id, limit)
            if history is None:
                self._reply(404, {"error": "not found"})
            else:
                self._reply(200, {"id": session_id, "messages": history})
        elif self.path == "/sessions":
            with _LOCK:
                state = load_state()
                prune(state)
                save_state(state)
                app = app_sessions(state)
                approvals = approvals_open(state)
            fixed = fixed_agents()
            chat = [
                *fixed,
                *sorted(
                    n for n, i in state["sessions"].items()
                    if i.get("chat") and n not in fixed
                ),
            ]
            self._reply(
                200,
                {
                    "sessions": session_names(state),
                    "active": state["active"],
                    "chat": chat,
                    "fixed": fixed,
                    "app": app,
                    "approvals": approvals,
                },
            )
        elif urlparse(self.path).path == "/approval":
            query = parse_qs(urlparse(self.path).query)
            key = (query.get("id") or [""])[0]
            try:
                wait = float((query.get("wait") or ["0"])[0])
            except ValueError:
                wait = 0.0
            if not RE_APPROVAL_ID.match(key):
                self._reply(400, {"error": "bad id"})
                return
            try:
                decision = approval_wait(key, wait)
            except KeyError:
                self._reply(404, {"error": "not found"})
                return
            self._reply(200, {"decision": decision})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._gate():
            return
        handlers = {
            "/prompt": self._prompt,
            "/sessions": self._new_session,
            "/switch": self._switch,
            "/end": self._end,
            "/approval": self._approval,
            "/approval/decide": self._approval_decide,
            "/approval/cancel": self._approval_cancel,
        }
        handler = handlers.get(self.path)
        if handler is None:
            self._reply(404, {"error": "not found"})
            return
        payload = self._body()
        if payload is None:
            self._reply(400, {"error": "bad request"})
            return
        handler(payload)

    def _prompt(self, payload: dict) -> None:
        prompt = self._prompt_of(payload)
        if prompt is None:
            self._reply(400, {"error": "bad prompt"})
            return
        with _LOCK:
            state = load_state()
            prune(state)
            name = state["active"]
            wanted = str(payload.get("session") or "")
            if wanted:
                # An answer to a question goes to the session that asked
                if not known(state, wanted):
                    self._reply(404, {"sessions": session_names(state)})
                    return
                name = wanted
            elif prompt.chat:
                # The chat always names its session; never the voice one by chance
                self._reply(400, {"error": "session missing"})
                return
            if name in state["sessions"]:
                state["sessions"][name]["last"] = time.time()
            save_state(state)
            try:
                session_id = claude_id(state, name)
            except OSError:
                session_id = ""
        if not session_id:
            self._reply(503, {"error": "claude session not running"})
            return
        if not running(name):
            self._reply(503, {"error": "claude session not running"})
            return
        # Alexa waits only a few seconds: confirm now, type in the background
        # (right after a restart the session may need a while to get ready)
        threading.Thread(
            target=_deliver_logged, args=(name, session_id, prompt), daemon=True
        ).start()
        self._reply(200, {"ok": True, "session": name})

    def _new_session(self, payload: dict) -> None:
        name = str(payload.get("name") or "")
        if not RE_NAME.match(name) or name == MAIN_SESSION:
            self._reply(400, {"error": "bad name"})
            return
        chat = payload.get("source") == SOURCE_CHAT
        prompt = self._prompt_of(payload) if payload.get("text") else None
        if payload.get("text") and prompt is None:
            self._reply(400, {"error": "bad prompt"})
            return
        if name in fixed_agents():
            # A fixed agent always exists; it only takes the prompt
            if prompt is not None:
                try:
                    session_id = claude_id(load_state(), name)
                except OSError:
                    session_id = ""
                if not session_id or not running(name):
                    self._reply(503, {"error": "claude session not running"})
                    return
                threading.Thread(
                    target=_deliver_logged,
                    args=(name, session_id, prompt),
                    daemon=True,
                ).start()
            self._reply(200, {"session": name, "existed": True})
            return
        with _LOCK:
            state = load_state()
            prune(state)
            if name in state["sessions"]:
                # Exists already: hand over the prompt (voice also switches)
                if not chat:
                    state["active"] = name
                state["sessions"][name]["last"] = time.time()
                save_state(state)
                session_id = state["sessions"][name]["id"]
                if prompt is not None:
                    threading.Thread(
                        target=_deliver_logged,
                        args=(name, session_id, prompt),
                        daemon=True,
                    ).start()
                self._reply(200, {"session": name, "existed": True})
                return
            same_kind = [
                i for n, i in state["sessions"].items()
                if bool(i.get("chat")) == chat and n not in fixed_agents()
            ]
            if len(same_kind) >= (MAX_CHAT_SESSIONS if chat else MAX_VOICE_SESSIONS):
                self._reply(409, {"sessions": session_names(state)})
                return
            session_id = str(uuid.uuid4())
            now = time.time()
            info: dict = {"id": session_id, "last": now, "created": now}
            if chat:
                info["chat"] = True
            else:
                state["active"] = name
            state["sessions"][name] = info
            save_state(state)
        # Starting Claude takes a while; Home Assistant gets its answer now
        threading.Thread(
            target=start_voice_session,
            args=(name, session_id, prompt),
            daemon=True,
        ).start()
        self._reply(200, {"session": name})

    def _switch(self, payload: dict) -> None:
        name = str(payload.get("name") or "")
        with _LOCK:
            state = load_state()
            prune(state)
            if not known(state, name):
                self._reply(404, {"sessions": session_names(state)})
                return
            state["active"] = name
            save_state(state)
        self._reply(200, {"active": name})

    def _end(self, payload: dict) -> None:
        name = str(payload.get("name") or "")
        with _LOCK:
            state = load_state()
            prune(state)
            if name in fixed_agents():
                self._reply(409, {"error": "fixed agent"})
                return
            if name == MAIN_SESSION or name not in state["sessions"]:
                self._reply(404, {"sessions": session_names(state)})
                return
            end_voice_session(name)
            del state["sessions"][name]
            if state["active"] == name:
                state["active"] = MAIN_SESSION
            save_state(state)
        _LOGGER.info("Voice session %s ended", name)
        self._reply(200, {"ok": True, "active": state["active"]})

    def _approval(self, payload: dict) -> None:
        key = approval_add(payload)
        if key is None:
            self._reply(400, {"error": "bad request"})
            return
        self._reply(200, {"id": key})

    def _approval_decide(self, payload: dict) -> None:
        key = str(payload.get("id") or "")
        ok = approval_decide(
            key, str(payload.get("behavior") or ""), str(payload.get("message") or "")
        )
        self._reply(200 if ok else 404, {"ok": ok})

    def _approval_cancel(self, payload: dict) -> None:
        approval_cancel(str(payload.get("id") or ""))
        self._reply(200, {"ok": True})

    def log_message(self, fmt: str, *args: object) -> None:
        _LOGGER.debug("%s %s", self.client_address[0], fmt % args)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not TOKEN_FILE.exists():
        raise SystemExit(f"Token file missing: {TOKEN_FILE}")
    threading.Thread(target=idle_reaper, daemon=True).start()
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    _LOGGER.info("Listening on %s:%s", BIND, PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
