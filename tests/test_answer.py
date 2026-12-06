"""Tests for the answer core that every voice path shares."""
from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.schlaue_antworten.answer import (
    HISTORY_SECONDS,
    OVERLOADED_TEXT,
    is_error_reply,
    is_unclear_reply,
)
from custom_components.schlaue_antworten.const import (
    DEFAULT_PROMPT_SHORT,
    DOMAIN,
    LEGACY_PROMPTS_SHORT,
)

from .conftest import ECHO, FakeAgents, SetupEntry
from .test_init import FALLBACK, OPTIONS, PRIMARY


def test_error_and_unclear_detection() -> None:
    """Empty and error replies count as errors, marked replies as unclear."""
    assert is_error_reply(None)
    assert is_error_reply("")
    assert is_error_reply("Error talking to API")
    assert not is_error_reply("Der Mond ist weit weg.")
    # A real answer may quote such words
    assert not is_error_reply(
        "'You exceeded your current quota' heißt: Du hast dein Kontingent überschritten."
    )
    # Google Generative AI out of quota (seen 03.12.2026, v1.5.23)
    assert is_error_reply(
        "Sorry, I had a problem getting a response from Google Generative AI.: "
        '{"error": {"code": 429, "message": "You exceeded your current quota", '
        '"status": "RESOURCE_EXHAUSTED"}}'
    )
    assert is_unclear_reply("[UNVERSTÄNDLICH]")
    assert is_unclear_reply("Unverständlich, bitte wiederholen.")
    assert not is_unclear_reply("Goethe war ein Dichter.")


async def test_answer_with_model_name(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """The spoken text names the model, the plain text does not."""
    entry = await setup_entry({**OPTIONS, "announce_model": True})
    agents.answers[PRIMARY] = "Goethe war ein *Dichter*."
    hass.states.async_set(PRIMARY, "ok", {"friendly_name": "Testmodell"})

    result = await hass.data[DOMAIN][entry.entry_id].answers.async_answer(
        "Wer war Goethe?", ECHO
    )
    assert result.text == "Goethe war ein Dichter."
    assert result.speech == "Goethe war ein Dichter. Beantwortet von Testmodell."
    assert result.agent == PRIMARY
    assert not result.error
    assert PRIMARY in result.agent_seconds


async def test_unclear_answer(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """A question the AI did not understand is reported as unclear."""
    entry = await setup_entry(OPTIONS)
    agents.answers[PRIMARY] = "[UNVERSTÄNDLICH]"
    engine = hass.data[DOMAIN][entry.entry_id].answers

    result = await engine.async_answer("blub", ECHO)
    assert result.unclear
    # A follow-up is never treated as unclear
    result = await engine.async_answer("blub", ECHO, is_followup=True)
    assert not result.unclear


async def test_overloaded_answer(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """Both agents failing gives the overloaded text."""
    entry = await setup_entry(OPTIONS)
    agents.answers[PRIMARY] = RuntimeError("down")
    agents.answers[FALLBACK] = "rate limit"
    result = await hass.data[DOMAIN][entry.entry_id].answers.async_answer("x?", ECHO)
    assert result.error
    assert result.speech == OVERLOADED_TEXT
    assert set(result.agent_seconds) == {PRIMARY, FALLBACK}


async def test_prompts(hass: HomeAssistant, setup_entry: SetupEntry) -> None:
    """Short and detailed templates take the question and the previous answer."""
    entry = await setup_entry(
        {
            **OPTIONS,
            "short_answers": True,
            "prompt_short": "Kurz: {question}",
            "prompt_detailed": "Lang: [question] (bisher: {previous_answer})",
        }
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    assert engine.build_prompt("Wer war Goethe?", ECHO) == "Kurz: Wer war Goethe?"
    assert (
        engine.build_prompt("Wer war Goethe?", ECHO, True, "Ein Dichter.")
        == "Lang: Wer war Goethe? (bisher: Ein Dichter.)"
    )


async def test_context_in_prompt(hass: HomeAssistant, setup_entry: SetupEntry) -> None:
    """With context enabled the prompt carries room, weather, people and wiki."""
    entry = await setup_entry(
        {
            **OPTIONS,
            "short_answers": False,
            "enable_ha_context": True,
            "custom_knowledge": "Gast-WLAN: blume\nMüll: Dienstag",
        }
    )
    hass.states.async_set("weather.home", "sunny", {"temperature": 12})
    hass.states.async_set("person.jan", "home", {"friendly_name": "Jan"})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    prompt = engine.build_prompt("Wetter? Wer ist zu Hause?", ECHO)
    assert prompt.startswith(
        "Wetter? Wer ist zu Hause? [Smart-Home-Kontext: Zeitpunkt: "
    )
    assert "Standort: Test Echo" in prompt
    assert "Wetter: sonnig, 12°C" in prompt
    assert "Zu Hause: Jan" in prompt
    assert "Haus-Fakten: Gast-WLAN: blume | Müll: Dienstag" in prompt


async def test_context_only_when_needed(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    """Weather and presence come along only when the question needs them."""
    entry = await setup_entry(
        {**OPTIONS, "short_answers": False, "enable_ha_context": True}
    )
    hass.states.async_set("weather.home", "sunny", {"temperature": 12})
    hass.states.async_set("person.jan", "home", {"friendly_name": "Jan"})
    engine = hass.data[DOMAIN][entry.entry_id].answers

    prompt = engine.build_prompt("Wer war Goethe?", ECHO)
    assert "Zeitpunkt: " in prompt
    assert "Standort: Test Echo" in prompt
    assert "Wetter:" not in prompt
    assert "Zu Hause:" not in prompt

    prompt = engine.build_prompt("Brauche ich heute eine Jacke?", ECHO)
    assert "Wetter: sonnig, 12°C" in prompt
    assert "Zu Hause:" not in prompt

    prompt = engine.build_prompt("Ist jemand daheim?", ECHO)
    assert "Zu Hause: Jan" in prompt
    assert "Wetter:" not in prompt

    # A follow-up gets the whole context
    prompt = engine.build_prompt("Wer war Goethe?", ECHO, True, "Ein Dichter.")
    assert "Wetter: sonnig, 12°C" in prompt
    assert "Zu Hause: Jan" in prompt


async def test_legacy_short_prompt_gets_new_default(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    """An entry that still holds an old default short prompt uses the new one."""
    entry = await setup_entry(
        {**OPTIONS, "short_answers": True, "prompt_short": LEGACY_PROMPTS_SHORT[1]}
    )
    prompt = hass.data[DOMAIN][entry.entry_id].answers.build_prompt("Wie hoch?", ECHO)
    assert prompt.startswith(
        DEFAULT_PROMPT_SHORT.replace("{question}", "Wie hoch?")[:40]
    )
    assert "Wie hoch?" in prompt


async def test_follow_up_question_gets_last_answer(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """A question right after an answer on the same Echo carries that answer."""
    entry = await setup_entry({**OPTIONS, "short_answers": False})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.answers[PRIMARY] = "Goethe war ein Dichter."
    await engine.async_answer("Wer war Goethe?", ECHO)

    prompt = engine.build_prompt("Und wie alt wurde er?", ECHO)
    assert "Vorherige Frage: Wer war Goethe?" in prompt
    assert "Vorherige Antwort: Goethe war ein Dichter." in prompt
    # Another Echo does not see it
    other = engine.build_prompt("Und wie alt?", "media_player.x")
    assert "Vorherige Frage" not in other
    # A detailed answer has its own previous answer
    assert "Vorherige Frage" not in engine.build_prompt("x", ECHO, True, "y")


async def test_follow_up_history_expires(
    hass: HomeAssistant, setup_entry: SetupEntry, monkeypatch: Any
) -> None:
    """After a few minutes the last answer is no longer added."""
    entry = await setup_entry({**OPTIONS, "short_answers": False})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    engine.remember(ECHO, "Wer war Goethe?", "Ein Dichter.")
    later = time.monotonic() + HISTORY_SECONDS + 1
    monkeypatch.setattr(
        "custom_components.schlaue_antworten.answer.time.monotonic", lambda: later
    )
    assert "Vorherige Frage" not in engine.build_prompt("Und wie alt?", ECHO)


async def test_current_questions_go_to_search_agent(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """Questions about current events go to the search agent first."""
    search = "conversation.search"
    entry = await setup_entry({**OPTIONS, "current_agent": search})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    assert engine.agents_for("Wie hat Bayern gestern gespielt?", False) == (
        search,
        PRIMARY,
    )
    assert engine.agents_for("Wer war Goethe?", False) == (PRIMARY, FALLBACK)
    # A detailed answer to a current question searches too (v1.5.19)
    assert engine.agents_for("Was gibt es heute Neues?", True) == (search, PRIMARY)

    agents.answers[search] = "Bayern spielte 2:1."
    result = await engine.async_answer("Wie hat Bayern gestern gespielt?", ECHO)
    assert result.agent == search
    assert result.text == "Bayern spielte 2:1."


async def test_without_search_agent_nothing_changes(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    """With no search agent set, current questions use the primary agent."""
    entry = await setup_entry(OPTIONS)
    engine = hass.data[DOMAIN][entry.entry_id].answers
    assert engine.agents_for("Was gibt es heute Neues?", False) == (PRIMARY, FALLBACK)


@pytest.mark.parametrize(
    "question",
    [
        "Was ist das Auswahlaxiom?",
        "Wie funktioniert eine Kurskorrektur?",
        "Wer erfand die Periodentabelle?",
        "Was bedeutet Morgenstern?",
        "Wie schwer ist ein Nachrichtensatellit?",
        "Was ist ein Preisnachlass?",
        "Ist 8 eine gerade Zahl?",
        "Wer war Kurt Tucholsky?",
        "Was hat der Papst auf dem Kopf?",
        "Wie macht man eine Dose auf?",
    ],
)
async def test_current_word_inside_another_word_is_no_current_question(
    hass: HomeAssistant, setup_entry: SetupEntry, question: str
) -> None:
    """'Auswahl' or 'Morgenstern' only contain a current word (v1.5.18)."""
    entry = await setup_entry({**OPTIONS, "current_agent": "conversation.search"})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    assert engine.agents_for(question, False) == (PRIMARY, FALLBACK)


@pytest.mark.parametrize(
    "question",
    [
        "Wie lauten die Ergebnisse?",
        "Wer hat die Bundestagswahl gewonnen?",
        "Wie steht der Dollarkurs?",
        "Wie ist der Spritpreis?",
        "Was kam in den Tagesnachrichten?",
        "Wie sind die Wahlergebnisse?",
        "Gibt es Neuigkeiten?",
        "Was ist gerade los in Berlin?",
        "Was sind die neuesten Nachrichten?",
        "Wer führt die Tabelle an?",
        "Wann hat der Baumarkt geöffnet?",
        "Wie stehen die Kurse?",
        "Wann sind die nächsten Wahlen?",
        "Was gibt es Neues diese Woche?",
        "Wann hat der Baumarkt offen?",
        "Hat die Apotheke am Sonntag offen?",
        "Haben die Läden in Hamburg auf?",
        "Wann öffnet das Freibad?",
        "Wann der Bäcker aufmacht?",
    ],
)
async def test_current_words_with_endings_still_count(
    hass: HomeAssistant, setup_entry: SetupEntry, question: str
) -> None:
    """Plural and case endings of a current word still count (v1.5.18)."""
    search = "conversation.search"
    entry = await setup_entry({**OPTIONS, "current_agent": search})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    assert engine.agents_for(question, False) == (search, PRIMARY)


async def test_search_agent_gets_a_head_start(
    hass: HomeAssistant,
    setup_entry: SetupEntry,
    agents: FakeAgents,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The faster agent without search does not join after the normal time limit.

    A web search takes longer than the primary time limit; the primary agent
    joins only after the longer head start (v1.5.19).
    """
    monkeypatch.setattr(
        "custom_components.schlaue_antworten.answer.CURRENT_HEAD_START", 0.4
    )
    search = "conversation.search"
    entry = await setup_entry(
        {**OPTIONS, "current_agent": search, "primary_timeout": 0.05}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.answers[search] = "Bayern spielte 2:1."
    agents.answers[PRIMARY] = "Das weiß ich nicht."
    agents.delays[search] = 0.2

    result = await engine.async_answer("Wie hat Bayern gestern gespielt?", ECHO)
    assert result.agent == search
    assert [call["agent_id"] for call in agents.calls] == [search]

    # A detailed answer does not race both agents from the start either
    agents.calls.clear()
    result = await engine.async_answer(
        "Wie hat Bayern gestern gespielt?",
        ECHO,
        is_followup=True,
        previous_answer="Bayern spielte 2:1.",
    )
    assert result.agent == search
    assert [call["agent_id"] for call in agents.calls] == [search]


async def test_question_after_a_search_searches_too(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """A follow-up to a searched question also goes to the search agent (v1.5.21).

    "Und wer hat die Tore geschossen?" has no current word of its own.
    """
    search = "conversation.search"
    entry = await setup_entry(
        {**OPTIONS, "current_agent": search, "short_answers": False}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.answers[search] = "Bayern gewann 2:1 gegen den HSV."
    agents.answers[PRIMARY] = "Goethe war ein Dichter."
    await engine.async_answer("Wie hat Bayern zuletzt gespielt?", ECHO)

    tore = "Und wer hat die Tore geschossen?"
    assert engine.agents_for(tore, False, ECHO) == (search, PRIMARY)
    assert engine.agents_for(tore, True, ECHO) == (search, PRIMARY)
    # Another Echo, or a question after a plain answer, does not search
    assert engine.agents_for(tore, False, "media_player.x") == (PRIMARY, FALLBACK)
    await engine.async_answer("Wer war Goethe?", "media_player.x")
    assert engine.agents_for(tore, False, "media_player.x") == (PRIMARY, FALLBACK)


async def test_an_agent_error_reply_falls_back(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """A reply marked as error is never spoken, the next agent answers (v1.5.23)."""
    search = "conversation.search"
    entry = await setup_entry({**OPTIONS, "current_agent": search})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.answers[search] = "Leider ist etwas schiefgelaufen."
    agents.errors[search] = "unknown"
    agents.answers[PRIMARY] = "Bayern spielte 2:1."

    result = await engine.async_answer("Wie hat Bayern gestern gespielt?", ECHO)
    assert result.agent == PRIMARY
    assert result.text == "Bayern spielte 2:1."
    # The answer came without a search: a follow-up does not search again
    assert engine.agents_for("Und wer hat die Tore geschossen?", False, ECHO) == (
        PRIMARY,
        FALLBACK,
    )


async def test_when_search_and_primary_fail_the_fallback_answers(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """One Google quota for search and primary agent: the fallback steps in."""
    search = "conversation.search"
    entry = await setup_entry({**OPTIONS, "current_agent": search})
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.errors[search] = "unknown"
    agents.errors[PRIMARY] = "unknown"
    agents.answers[search] = agents.answers[PRIMARY] = "Sorry, I had a problem."
    agents.answers[FALLBACK] = "Bayern spielte 2:1."

    result = await engine.async_answer("Wie hat Bayern gestern gespielt?", ECHO)
    assert result.agent == FALLBACK
    assert result.text == "Bayern spielte 2:1."
    assert not result.error


async def test_slow_primary_after_failed_search_does_not_hold_the_answer(
    hass: HomeAssistant,
    setup_entry: SetupEntry,
    agents: FakeAgents,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The search fails at once, the primary agent hangs: the fallback joins.

    03.12.: the search agent was out of quota, the free router alone took
    49 s for an opening-hours question. The configured fallback joins after
    the primary time limit like in a normal race (v1.5.24).
    """
    search = "conversation.search"
    entry = await setup_entry(
        {**OPTIONS, "current_agent": search, "primary_timeout": 0.1}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.errors[search] = "unknown"
    agents.answers[search] = "Sorry, I had a problem."
    agents.answers[PRIMARY] = "Die Sparkasse öffnet um neun."
    agents.delays[PRIMARY] = 5
    agents.answers[FALLBACK] = "Die Sparkasse öffnet um 9 Uhr."

    started = asyncio.get_running_loop().time()
    result = await engine.async_answer("Wann öffnet die Sparkasse?", ECHO)
    assert asyncio.get_running_loop().time() - started < 1
    assert result.agent == FALLBACK
    assert result.text == "Die Sparkasse öffnet um 9 Uhr."
    # The slow primary agent was stopped once the fallback answered
    assert PRIMARY in agents.cancelled
    # Every handover shows in the log
    assert f"Starting fallback agent {PRIMARY} ({search} gave no valid" in caplog.text
    assert f"Starting fallback agent {FALLBACK}" in caplog.text


async def test_primary_still_wins_when_it_answers_in_time_after_search_failed(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """A primary agent that answers within the time limit needs no fallback."""
    search = "conversation.search"
    entry = await setup_entry(
        {**OPTIONS, "current_agent": search, "primary_timeout": 0.5}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.errors[search] = "unknown"
    agents.answers[search] = "Sorry, I had a problem."
    agents.answers[PRIMARY] = "Die Sparkasse öffnet um neun."
    agents.answers[FALLBACK] = "Die Sparkasse öffnet um 9 Uhr."

    result = await engine.async_answer("Wann öffnet die Sparkasse?", ECHO)
    assert result.agent == PRIMARY
    assert [call["agent_id"] for call in agents.calls] == [search, PRIMARY]


async def test_failed_primary_hands_over_while_the_search_still_hangs(
    hass: HomeAssistant,
    setup_entry: SetupEntry,
    agents: FakeAgents,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing agent brings in the next one at once, not after a time limit."""
    monkeypatch.setattr(
        "custom_components.schlaue_antworten.answer.CURRENT_HEAD_START", 0.1
    )
    search = "conversation.search"
    entry = await setup_entry(
        {**OPTIONS, "current_agent": search, "primary_timeout": 0.5}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.answers[search] = "Bayern spielte 2:1."
    agents.delays[search] = 10
    agents.errors[PRIMARY] = "unknown"
    agents.answers[PRIMARY] = "Sorry, I had a problem."
    agents.answers[FALLBACK] = "Bayern spielte 2:1."

    started = asyncio.get_running_loop().time()
    result = await engine.async_answer("Wie hat Bayern gestern gespielt?", ECHO)
    # The primary agent joins after 0.5 s and fails; the fallback does not
    # wait another 0.5 s
    assert asyncio.get_running_loop().time() - started < 0.85
    assert result.agent == FALLBACK
    assert search in agents.cancelled


async def test_hanging_primary_is_replaced_even_with_time_limit_zero(
    hass: HomeAssistant,
    setup_entry: SetupEntry,
    agents: FakeAgents,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """"0 = fallback only on a failure" does not let a primary agent hang."""
    monkeypatch.setattr(
        "custom_components.schlaue_antworten.answer.CURRENT_HEAD_START", 0.2
    )
    search = "conversation.search"
    entry = await setup_entry(
        {**OPTIONS, "current_agent": search, "primary_timeout": 0}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.errors[search] = "unknown"
    agents.answers[search] = "Sorry, I had a problem."
    agents.answers[PRIMARY] = "Die Sparkasse öffnet um neun."
    agents.delays[PRIMARY] = 10
    agents.answers[FALLBACK] = "Die Sparkasse öffnet um 9 Uhr."

    started = asyncio.get_running_loop().time()
    result = await engine.async_answer("Wann öffnet die Sparkasse?", ECHO)
    assert asyncio.get_running_loop().time() - started < 1.5
    assert result.agent == FALLBACK


async def test_search_agent_equal_to_primary_is_no_search(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """The same agent for search and primary makes no question a search (v1.5.25).

    Before, every question waited 4.5 s for the fallback instead of the time
    limit, and every answer was remembered as searched.
    """
    entry = await setup_entry(
        {**OPTIONS, "current_agent": PRIMARY, "primary_timeout": 0.1}
    )
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.answers[PRIMARY] = "Goethe war ein Dichter."
    agents.delays[PRIMARY] = 5
    agents.answers[FALLBACK] = "Goethe war ein deutscher Dichter."

    started = asyncio.get_running_loop().time()
    result = await engine.async_answer("Wer war Goethe?", ECHO)
    assert asyncio.get_running_loop().time() - started < 1
    assert result.agent == FALLBACK
    assert not engine._searched_just_now(ECHO)


async def test_assist_codes_stay_answers(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    """Only an agent that failed is skipped, not Assist saying it found nothing."""
    entry = await setup_entry(OPTIONS)
    engine = hass.data[DOMAIN][entry.entry_id].answers
    agents.errors[PRIMARY] = "no_valid_targets"
    agents.answers[PRIMARY] = "Im Wohnzimmer gibt es kein Licht."

    result = await engine.async_answer("Ist im Wohnzimmer Licht an?", ECHO)
    assert result.agent == PRIMARY
    assert result.text == "Im Wohnzimmer gibt es kein Licht."
