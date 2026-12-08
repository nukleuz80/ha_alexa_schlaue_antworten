#!/usr/bin/env python3
"""Stop hook of the Claude sessions started for Alexa.

When Claude has finished a turn that started with a voice prompt
("[Alexa · ...] ..."), the answer is posted back to Home Assistant, which
speaks it on the Echo that asked. A turn started from the chat panel of
Home Assistant ("[HA-Chat] ...") goes back to the chat, with the prompt id
and reply token the bridge noted. Any other turn is left alone.
The hook never blocks Claude: every problem ends in exit code 0.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.request

STATE_DIR = Path(
    os.environ.get("CLAUDE_ALEXA_STATE", Path.home() / "claude-alexa/state")
)
PENDING_DIR = STATE_DIR / "pending"
PENDING_SECONDS = 30 * 60
PREFIX = "[Alexa"
CHAT_PREFIX = "[HA-Chat]"
INTERRUPTED = "[Request interrupted by user"
# Seconds a transcript time may lie before the noted pending time
CLOCK_SLACK = 5
# Long typed prompts are stored as a paste: <pasted_content id="..."> ... text
RE_PASTE_START = re.compile(r"^\s*<pasted_content[^>]*>\s*")


def _text_of(content: object) -> str:
    """Return the text blocks of a message content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _time_of(value: object) -> float | None:
    """Return the epoch time of a transcript timestamp, None without one."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def outside_turn(
    transcript: Path, prefix: str, since: float
) -> tuple[str, str, list[str]]:
    """Return the prompt from outside and what Claude wrote after it.

    Looks for the last prompt with this prefix that is not older than "since"
    (the time the bridge noted it). Typed while Claude works, it is stored as a
    "queued_command" attachment instead of a user entry. Other entries after it
    (messages of other sessions, task notifications) do not end the turn; an
    interruption by the user does.
    """
    prompt, answer = "", ""
    parts: list[str] = []
    with transcript.open(encoding="utf-8") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("isSidechain"):
                continue
            kind = entry.get("type")
            content = (entry.get("message") or {}).get("content")
            if kind == "assistant":
                text = _text_of(content).strip()
                if prompt and text:
                    answer = text
                    parts.append(text)
                continue
            if kind == "attachment":
                attachment = entry.get("attachment") or {}
                if attachment.get("type") != "queued_command":
                    continue
                content = attachment.get("prompt")
            elif kind != "user":
                continue
            # Tool results come as user entries too; they carry no text block
            text = RE_PASTE_START.sub("", _text_of(content).strip())
            if text.startswith(INTERRUPTED):
                prompt, answer, parts = "", "", []
            elif text.startswith(prefix):
                stamp = _time_of(entry.get("timestamp"))
                if stamp is None or stamp >= since - CLOCK_SLACK:
                    prompt, answer, parts = text, "", []
    return prompt, answer, parts


def post_answer(pending_file: Path, prefix: str, transcript: Path, last: str) -> None:
    """Post the answer a pending file waits for, if its turn has one."""
    try:
        pending = json.loads(pending_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pending_file.unlink(missing_ok=True)
        return
    since = float(pending.get("time", 0))
    if time.time() - since > PENDING_SECONDS:
        pending_file.unlink(missing_ok=True)
        return
    prompt, answer, parts = outside_turn(transcript, prefix, since)
    if not prompt:
        return  # another turn; the prompt from outside may still be queued
    if prefix == CHAT_PREFIX and parts:
        # The HA chat shows the whole turn, including the texts Claude wrote
        # between tool calls; Alexa only reads out the final answer
        if last and last not in parts:
            parts.append(last)
        answer = "\n\n".join(parts)
    else:
        answer = last or answer
    if not answer:
        return

    pending_file.unlink(missing_ok=True)
    body = {"text": answer, "session": pending.get("session") or "alexa"}
    extra = pending.get("reply_extra")
    if isinstance(extra, dict):
        body.update({str(key): str(value) for key, value in extra.items()})
    request = urllib.request.Request(
        pending["reply_url"],
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=8):
            pass
    except OSError as err:
        print(f"Antwort an Home Assistant fehlgeschlagen: {err}", file=sys.stderr)


def main() -> None:
    try:
        hook = json.load(sys.stdin)
    except ValueError:
        return
    # Each session has its own pending file, named after its Claude session id
    session_id = str(hook.get("session_id") or "")
    if not session_id or "/" in session_id:
        return
    transcript = hook.get("transcript_path")
    if not transcript or not Path(transcript).exists():
        return
    last = str(hook.get("last_assistant_message") or "").strip()
    for name, prefix in (
        (f"{session_id}.chat.json", CHAT_PREFIX),
        (f"{session_id}.json", PREFIX),
    ):
        if (PENDING_DIR / name).exists():
            post_answer(PENDING_DIR / name, prefix, Path(transcript), last)


if __name__ == "__main__":
    try:
        main()
    except Exception as err:  # noqa: BLE001 - never break the Claude session
        print(f"Alexa-Stop-Hook: {err}", file=sys.stderr)
    sys.exit(0)
