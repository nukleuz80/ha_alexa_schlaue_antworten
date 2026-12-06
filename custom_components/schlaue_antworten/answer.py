"""Answer core of Schlaue Antworten: build the prompt, ask the AI, clean the reply.

This module knows nothing about how the answer is spoken. Alexa Media, the own
Alexa skill and later an Assist agent all use the same AnswerEngine.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CODEWORD_UNVERSTAENDLICH,
    CONF_ANNOUNCE_MODEL,
    CONF_CURRENT_AGENT,
    CONF_CUSTOM_KNOWLEDGE,
    CONF_ENABLE_HA_CONTEXT,
    CONF_FALLBACK_AGENT,
    CONF_PRIMARY_AGENT,
    CONF_PRIMARY_TIMEOUT,
    CONF_PROMPT_DETAILED,
    CONF_PROMPT_SHORT,
    CONF_SHORT_ANSWERS,
    DEFAULT_ANNOUNCE_MODEL,
    DEFAULT_CURRENT_AGENT,
    DEFAULT_CUSTOM_KNOWLEDGE,
    DEFAULT_ENABLE_HA_CONTEXT,
    DEFAULT_FALLBACK_AGENT,
    DEFAULT_PRIMARY_AGENT,
    DEFAULT_PRIMARY_TIMEOUT,
    DEFAULT_PROMPT_DETAILED,
    DEFAULT_PROMPT_SHORT,
    DEFAULT_SHORT_ANSWERS,
    LEGACY_PROMPTS_DETAILED,
    LEGACY_PROMPTS_SHORT,
)

_LOGGER = logging.getLogger(__name__)

RE_MARKDOWN = re.compile(r"[*#`_~]")

ERROR_PATTERNS = (
    "503",
    "service unavailable",
    "servererror",
    "high demand",
    "error talking",
    "api error",
    "rate limit",
    # Google Generative AI out of quota: an English error with JSON (v1.5.23)
    "resource_exhausted",
    "sorry, i had a problem getting a response from",
)

# Error codes of a conversation agent that could not answer at all (v1.5.23)
AGENT_FAILURES = (None, "unknown", "failed_to_handle")

UNCLEAR_MARKERS = (
    "[unverständlich]",
    "ich habe die frage leider nicht verstanden",
    "das ergibt leider keinen sinn",
)

OVERLOADED_TEXT = (
    "Die KI ist im Moment leider überlastet. "
    "Bitte versuche es in einem Moment noch einmal."
)

WEEKDAYS_DE = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
MONTHS_DE = ("", "Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember")

# Words that show a question needs the weather or who is at home. Everything
# else gets only time and room, which keeps the prompt short and fast.
WEATHER_WORDS = (
    "wetter", "regen", "regnet", "schnee", "schneit", "sonne", "sonnig", "wind",
    "sturm", "gewitter", "nebel", "temperatur", "grad", "warm", "kalt", "frost",
    "draußen", "draussen", "jacke", "schirm", "anziehen", "grill", "wäsche",
    "fahrrad", "spazieren", "garten",
)
PRESENCE_WORDS = (
    "zu hause", "zuhause", "daheim", "wer ist", "wer sind", "jemand", "niemand",
    "anwesend", "unterwegs", "allein",
)

# Words that show a question is about current events; it then goes to the
# agent with web search first. They count as a word of their own, with an ending
# like 'Ergebnisse' or 'Wahlen' (v1.5.18)
CURRENT_WORDS = (
    "heute", "gestern", "morgen", "aktuell", "gerade", "neueste", "neuesten",
    "news", "gespielt", "spieltag", "tabelle", "neuigkeit", "neuigkeiten",
    "bundesliga", "geöffnet", "geoeffnet", "öffnungszeit", "offen hat",
    "dieses jahr", "diese woche", "letzte woche", "zuletzt", "wochenende",
)
# Words that also count as the last part of a compound: 'Bundestagswahl',
# 'Dollarkurs', 'Spritpreis', 'Tagesnachrichten', 'Wahlergebnisse'
CURRENT_TAILS = ("wahl", "kurs", "preis", "nachrichten", "ergebnis")
# Phrases that contain a current word without being about current events
NOT_CURRENT = re.compile(r"\b(?:un)?gerade[nr]?\s+zahl", re.IGNORECASE)
# Opening hours asked in other words: 'Wann hat der Baumarkt offen?',
# 'Hat die Apotheke auf?', 'Wann öffnet das Freibad?' (v1.5.19)
OPENING_PATTERN = re.compile(
    r"\b(?:hat|haben)\b(?:\s+\S+){0,6}?\s+(?:offen\b|auf\s*[?.!]?\s*$)"
    r"|\b(?:öffnet|oeffnet|aufmacht)\b"
)
# The search agent needs this long before the primary agent joins: a web
# search takes longer than a plain answer, and the faster agent without search
# should not win a question about current events (v1.5.19)
CURRENT_HEAD_START = 4.5

# A question within this time after the last answer on the same Echo gets the
# last question and answer, so "Und wie alt wurde er?" works
HISTORY_SECONDS = 180.0
HISTORY_TEXT_LENGTH = 300


def _mentions(question: str, words: tuple[str, ...]) -> bool:
    """Return True if the question contains one of the words."""
    lower = question.casefold()
    return any(word in lower for word in words)


def _is_current_question(question: str) -> bool:
    """Return True if the question is about current events (v1.5.18).

    A current word counts on its own with an ending ('Ergebnisse', 'Wahlen'), not
    at the start of a longer word: 'Auswahl' or 'Morgenstern' are no current
    question. A few words also count at the end of a compound ('Dollarkurs').
    """
    lower = NOT_CURRENT.sub(" ", question.casefold())
    return bool(_CURRENT_PATTERN.search(lower) or OPENING_PATTERN.search(lower))


def _word_choices(words: tuple[str, ...]) -> str:
    """Return the words as alternatives of a regular expression."""
    return "|".join(re.escape(word) for word in words)


_ENDING = r"(?:e|en|er|es|n|s|se|sen|ses)?\b"
_CURRENT_PATTERN = re.compile(
    rf"\b(?:{_word_choices(CURRENT_WORDS)}){_ENDING}"
    rf"|(?:{_word_choices(CURRENT_TAILS)}){_ENDING}"
)


WEATHER_TRANSLATIONS = {
    "clear-night": "klar",
    "cloudy": "bewölkt",
    "exceptional": "außergewöhnlich",
    "fog": "neblig",
    "hail": "Hagel",
    "lightning": "Gewitter",
    "lightning-rainy": "Gewitter mit Regen",
    "partlycloudy": "teilweise bewölkt",
    "pouring": "starker Regen",
    "rainy": "regnerisch",
    "snowy": "schneereich",
    "snowy-rainy": "Schneeregen",
    "sunny": "sonnig",
    "windy": "windig",
    "windy-variant": "windig",
}


@dataclass
class AnswerResult:
    """What the AI answered and how long it took."""

    text: str = ""
    """Cleaned answer without the model name."""
    speech: str = ""
    """What is spoken: the answer, plus the model name if enabled."""
    agent: str | None = None
    error: bool = False
    unclear: bool = False
    before_ai_seconds: float = 0.0
    llm_seconds: float = 0.0
    agent_seconds: dict[str, float] = field(default_factory=dict)
    timing_text: str = ""


def _fill(template: str, key: str, value: str) -> tuple[str, bool]:
    """Replace {key} or [key] in a prompt template."""
    for marker in (f"{{{key}}}", f"[{key}]"):
        if marker in template:
            return template.replace(marker, value), True
    return template, False


def is_error_reply(speech: str | None) -> bool:
    """Return True if an agent reply is empty or an error message."""
    if not speech:
        return True
    lower = speech.lower()
    return any(pattern in lower for pattern in ERROR_PATTERNS)


def is_unclear_reply(speech: str) -> bool:
    """Return True if the AI marked the question as not understood."""
    stripped = speech.strip()
    lower = stripped.lower()
    return (
        CODEWORD_UNVERSTAENDLICH in stripped
        or lower.startswith("unverständlich")
        or any(marker in lower for marker in UNCLEAR_MARKERS)
    )


class AnswerEngine:
    """Turn a question into a spoken answer using the configured agents."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the engine."""
        self.hass = hass
        self.entry = entry
        # Last question and answer per Echo: (question, answer, monotonic time)
        # and whether it went to the search agent (v1.5.21)
        self._history: dict[str, tuple[str, str, float, bool]] = {}

    def build_prompt(
        self,
        question: str,
        device: str,
        is_followup: bool = False,
        previous_answer: str = "",
    ) -> str:
        """Build the prompt for the AI from the templates and the context."""
        opts = self.entry.options
        if is_followup:
            template = opts.get(CONF_PROMPT_DETAILED, DEFAULT_PROMPT_DETAILED)
            if template in LEGACY_PROMPTS_DETAILED:
                template = DEFAULT_PROMPT_DETAILED
            prompt, found = _fill(template, "question", question)
            if not found:
                prompt = f"{prompt.strip()}: {question}"

            prev_text = previous_answer if previous_answer else "Keine Vorabinformation"
            prompt, found = _fill(prompt, "previous_answer", prev_text)
            if not found and previous_answer:
                prompt = (
                    f"{prompt} Bereits gegebene Kurzantwort (nicht wiederholen, sondern neue Aspekte und wichtige Infos ergänzen): {previous_answer}"
                )
        elif opts.get(CONF_SHORT_ANSWERS, DEFAULT_SHORT_ANSWERS):
            template = opts.get(CONF_PROMPT_SHORT, DEFAULT_PROMPT_SHORT)
            if template in LEGACY_PROMPTS_SHORT:
                template = DEFAULT_PROMPT_SHORT
            prompt, found = _fill(template, "question", question)
            if not found:
                prompt = f"{template.strip()}: {question}"
        else:
            prompt = question

        if not is_followup and (history := self._recent_history(device)):
            prompt = f"{prompt} {history}"

        # A follow-up may need what the short answer left out, so it gets all
        context_str = self.ha_context_summary(
            device, None if is_followup else question
        )
        if context_str:
            prompt = f"{prompt} {context_str}"
        return prompt

    def _recent_history(self, device: str) -> str:
        """Return the last question and answer on this Echo, if it was just now."""
        last = self._history.get(device)
        if last is None or time.monotonic() - last[2] > HISTORY_SECONDS:
            return ""
        question, answer = (
            text[:HISTORY_TEXT_LENGTH] for text in (last[0], last[1])
        )
        return (
            f"[Vorherige Frage: {question} | Vorherige Antwort: {answer} | "
            "Nur nutzen, wenn die neue Frage daran anknüpft.]"
        )

    def remember(
        self, device: str, question: str, answer: str, searched: bool = False
    ) -> None:
        """Keep the last answered question for a following question."""
        self._history[device] = (question, answer, time.monotonic(), searched)

    def _searched_just_now(self, device: str) -> bool:
        """Return True if the last question on this Echo went to the search agent.

        "Und wer hat die Tore geschossen?" right after "Wie hat Bayern gespielt?"
        has no current word, but needs the web search just the same.
        """
        last = self._history.get(device)
        return (
            last is not None
            and last[3]
            and time.monotonic() - last[2] <= HISTORY_SECONDS
        )

    def agents_for(
        self, question: str, is_followup: bool, device: str = ""
    ) -> tuple[str, str | None]:
        """Return the primary and fallback agent for a question.

        A question about current events goes to the agent with web search
        first and the normal primary agent becomes its fallback. A detailed
        answer gets the original question, so it searches too (v1.5.19). A
        question right after a searched one on the same Echo searches as well
        (v1.5.21).
        """
        opts = self.entry.options
        primary = opts.get(CONF_PRIMARY_AGENT, DEFAULT_PRIMARY_AGENT)
        fallback = opts.get(CONF_FALLBACK_AGENT, DEFAULT_FALLBACK_AGENT)
        current = opts.get(CONF_CURRENT_AGENT, DEFAULT_CURRENT_AGENT)
        if (
            current
            and current != primary
            and (_is_current_question(question) or self._searched_just_now(device))
        ):
            return current, primary
        return primary, fallback

    async def _async_ask_agent(self, agent_id: str, prompt: str) -> str | None:
        """Ask one conversation agent and return its plain speech."""
        res = await self.hass.services.async_call(
            "conversation",
            "process",
            {"agent_id": agent_id, "text": prompt},
            blocking=True,
            return_response=True,
        )
        if res and isinstance(res, dict):
            response = res.get("response") or {}
            speech = ((response.get("speech") or {}).get("plain") or {}).get("speech")
            # An agent that failed says so in plain text, which is never an answer;
            # Assist's own codes ('no_intent_match' …) stay answers (v1.5.23)
            code = (response.get("data") or {}).get("code")
            if response.get("response_type") == "error" and code in AGENT_FAILURES:
                _LOGGER.warning(
                    "Agent %s answered with an error: %s", agent_id, str(speech)[:200]
                )
                return None
            return speech
        return None

    async def _async_timed_ask(
        self, agent_id: str, prompt: str, started: float, seconds: dict[str, float]
    ) -> str | None:
        """Ask one agent, note how long it took and return a valid reply or None."""
        try:
            speech = await self._async_ask_agent(agent_id, prompt)
        except Exception as err:  # noqa: BLE001 - any agent failure counts as no answer
            _LOGGER.warning("Agent %s failed: %s", agent_id, err)
            speech = None
        seconds[agent_id] = time.monotonic() - started
        return None if is_error_reply(speech) else speech

    async def _async_race(
        self,
        prompt: str,
        agents: list[str],
        timeouts: list[float],
        seconds: dict[str, float],
        *,
        start_both: bool = False,
    ) -> tuple[str | None, str | None]:
        """Return the first valid reply and its agent.

        The first agent starts alone. The next agent of the chain joins as soon
        as a running agent fails, or `timeouts[i]` seconds after agent i joined
        without an answer (0 = only on a failure), or the second at once with
        `start_both`. The slower agents are cancelled once one has
        answered. Each joining agent brings its own time limit, so a slow agent
        never holds the answer while another one waits (v1.5.24).
        """
        starts: dict[str, float] = {}
        tasks: dict[asyncio.Task[str | None], str] = {}
        waiting = list(agents)
        deadline: float | None = None

        def _start_next(reason: str) -> None:
            nonlocal deadline
            if not waiting:
                return
            agent = waiting.pop(0)
            if starts:
                _LOGGER.info("Starting fallback agent %s (%s)", agent, reason)
            now = time.monotonic()
            starts[agent] = now
            task = asyncio.create_task(
                self._async_timed_ask(agent, prompt, now, seconds)
            )
            tasks[task] = agent
            # The time limit counts from the moment this agent joined
            index = len(starts) - 1
            limit = timeouts[index] if index < len(timeouts) else 0
            deadline = now + limit if limit > 0 and waiting else None

        _start_next("first agent")
        if start_both:
            _start_next("detailed answer, both agents race")

        try:
            while tasks:
                wait_for = (
                    None if deadline is None else max(0.0, deadline - time.monotonic())
                )
                done, _pending = await asyncio.wait(
                    tasks, timeout=wait_for, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    _start_next("no answer within the time limit")
                    continue
                for task in done:
                    agent = tasks.pop(task)
                    speech = task.result()
                    if speech:
                        return speech, agent
                    # A failed agent hands over at once, even while another
                    # one still runs
                    _start_next(f"{agent} gave no valid answer")
            return None, None
        finally:
            # The slower agents are stopped; their time so far still shows in the log
            for task, agent in tasks.items():
                task.cancel()
                seconds[agent] = time.monotonic() - starts[agent]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def async_answer(
        self,
        question: str,
        device: str,
        *,
        is_followup: bool = False,
        previous_answer: str = "",
        start_time: float | None = None,
        path: str = "",
    ) -> AnswerResult:
        """Race the primary and fallback agent and clean the winning reply."""
        if start_time is None:
            start_time = time.monotonic()
        opts = self.entry.options
        primary_agent, fallback_agent = self.agents_for(
            question, is_followup, device
        )

        prompt = self.build_prompt(question, device, is_followup, previous_answer)
        result = AnswerResult(agent=primary_agent)
        prompt_ready = time.monotonic()
        result.before_ai_seconds = prompt_ready - start_time

        timeout = float(opts.get(CONF_PRIMARY_TIMEOUT, DEFAULT_PRIMARY_TIMEOUT) or 0)
        current_agent = opts.get(CONF_CURRENT_AGENT, DEFAULT_CURRENT_AGENT)
        # agents_for only routes to a search agent that differs from the
        # primary one; the same agent for both is no search (v1.5.25)
        searching = (
            bool(current_agent)
            and current_agent != opts.get(CONF_PRIMARY_AGENT, DEFAULT_PRIMARY_AGENT)
            and primary_agent == current_agent
        )
        chain = [primary_agent]
        timeouts = [max(timeout, CURRENT_HEAD_START) if searching else timeout]
        if fallback_agent and fallback_agent != primary_agent:
            chain.append(fallback_agent)
        configured_fallback = opts.get(CONF_FALLBACK_AGENT, DEFAULT_FALLBACK_AGENT)
        if searching and configured_fallback and configured_fallback not in chain:
            # After the search agent, the primary agent gets the normal time
            # limit, then the configured fallback joins: one Google quota for
            # search and primary, or a primary agent that hangs (v1.5.23/1.5.24)
            chain.append(configured_fallback)
            # Even with "0 = fallback only on a failure" a hanging primary
            # agent may not hold the answer for long
            timeouts.append(timeout if timeout > 0 else CURRENT_HEAD_START)
        raw_speech, winner = await self._async_race(
            prompt,
            chain,
            timeouts,
            result.agent_seconds,
            # Detailed answers are long; the faster of both agents wins, except
            # when the answer needs the web search
            start_both=is_followup and not searching,
        )
        is_error = raw_speech is None
        if winner:
            result.agent = winner

        result.llm_seconds = time.monotonic() - prompt_ready
        result.timing_text = " → ".join(
            f"{self.agent_display_name(agent)} {seconds:.1f}s"
            for agent, seconds in result.agent_seconds.items()
        )
        _LOGGER.info(
            "Timing (%s): before AI %.2fs, AI %.2fs [%s]",
            path,
            result.before_ai_seconds,
            result.llm_seconds,
            ", ".join(
                f"{agent} {seconds:.2f}s"
                for agent, seconds in result.agent_seconds.items()
            ),
        )

        if is_error or not raw_speech:
            result.error = True
            result.text = result.speech = OVERLOADED_TEXT
            return result

        if not is_followup and is_unclear_reply(raw_speech):
            result.unclear = True
            return result

        result.text = RE_MARKDOWN.sub("", raw_speech).strip()
        if not is_followup:
            # Only an answer of the search agent makes follow-ups search (v1.5.23)
            self.remember(
                device, question, result.text, searching and winner == current_agent
            )
        if opts.get(CONF_ANNOUNCE_MODEL, DEFAULT_ANNOUNCE_MODEL):
            agent_name = self.agent_display_name(result.agent or "")
            result.speech = f"{result.text} Beantwortet von {agent_name}."
        else:
            result.speech = result.text
        return result

    def agent_display_name(self, agent_id: str) -> str:
        """Get a human-friendly name for the conversation agent."""
        if "google" in agent_id or "gemini" in agent_id:
            return "Google Gemini"
        if "claude" in agent_id or "anthropic" in agent_id:
            return "Claude Sonnet"
        if "auto_router" in agent_id:
            return "Auto Router"
        if "owl" in agent_id:
            return "Owl Alpha"

        state = self.hass.states.get(agent_id)
        if state and state.attributes.get("friendly_name"):
            return str(state.attributes["friendly_name"])

        return "KI"

    def ha_context_summary(self, device: str, question: str | None = None) -> str:
        """Build a compact, single-line Smart Home context block for the prompt.

        Time, room and house facts always come along. Weather and presence only
        when the question asks for them, or always if no question is given.
        """
        opts = self.entry.options
        if not opts.get(CONF_ENABLE_HA_CONTEXT, DEFAULT_ENABLE_HA_CONTEXT):
            return ""

        parts: list[str] = []

        # 1. Date & Time
        now = dt_util.now()
        weekday = WEEKDAYS_DE[now.weekday()]
        month_name = MONTHS_DE[now.month] if 1 <= now.month <= 12 else str(now.month)
        parts.append(
            f"Zeitpunkt: {weekday}, {now.day}. {month_name} {now.year}, {now.strftime('%H:%M')} Uhr"
        )

        # 2. Room / Location
        dev_state = self.hass.states.get(device)
        room_name = (
            dev_state.attributes.get("friendly_name")
            if dev_state and dev_state.attributes.get("friendly_name")
            else device.replace("media_player.", "").replace("_", " ").title()
        )
        parts.append(f"Standort: {room_name}")

        # 3. Weather
        weather_entity: str | None = None
        if self.hass.states.get("weather.hildesheim"):
            weather_entity = "weather.hildesheim"
        else:
            weather_states = self.hass.states.async_all("weather")
            if weather_states:
                weather_entity = weather_states[0].entity_id

        if weather_entity and (question is None or _mentions(question, WEATHER_WORDS)):
            w = self.hass.states.get(weather_entity)
            if w and w.state not in ("unavailable", "unknown"):
                cond_de = WEATHER_TRANSLATIONS.get(w.state.lower(), w.state)
                temp: Any = w.attributes.get("temperature")
                if temp is not None:
                    parts.append(f"Wetter: {cond_de}, {temp}°C")
                else:
                    parts.append(f"Wetter: {cond_de}")

        # 4. Presence (who is home)
        person_states = self.hass.states.async_all("person")
        if person_states and (question is None or _mentions(question, PRESENCE_WORDS)):
            home_persons = [
                str(p.attributes.get("friendly_name") or p.entity_id.replace("person.", "").title())
                for p in person_states
                if p.state == "home" and not p.entity_id.endswith(".mcp")
            ]
            if home_persons:
                parts.append(f"Zu Hause: {', '.join(home_persons)}")

        # 5. Custom Knowledge / House Wiki
        custom_knowledge = str(
            opts.get(CONF_CUSTOM_KNOWLEDGE, DEFAULT_CUSTOM_KNOWLEDGE) or ""
        ).strip()
        if custom_knowledge:
            clean_lines = " | ".join(
                line.strip() for line in custom_knowledge.splitlines() if line.strip()
            )
            parts.append(f"Haus-Fakten: {clean_lines}")

        return f"[Smart-Home-Kontext: {' | '.join(parts)}]"
