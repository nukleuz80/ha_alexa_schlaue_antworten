"""Tests for the LLM API that voice satellites use."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from custom_components.schlaue_antworten.claude_bridge import (
    BridgeReply,
    SendResult,
)
from custom_components.schlaue_antworten.llm_api import LLM_API_ID

from .conftest import FakeAgents, SetupEntry

PRIMARY = "conversation.primary"
OPTIONS = {
    "primary_agent": PRIMARY,
    "fallback_agent": "",
    "enable_ha_context": False,
    "announce_model": False,
}


def _context() -> llm.LLMContext:
    return llm.LLMContext(
        platform="test", context=None, language="de", assistant="conversation",
        device_id=None,
    )


async def _tool(hass: HomeAssistant, name: str, args: dict[str, Any]) -> Any:
    instance = await llm.async_get_api(hass, LLM_API_ID, _context())
    tool = next(t for t in instance.tools if t.name == name)
    return await tool.async_call(
        hass, llm.ToolInput(tool_name=name, tool_args=args), _context()
    )


async def test_api_lives_with_the_entry(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    """The API is listed while the entry is loaded and gone after unloading."""
    entry = await setup_entry(OPTIONS)
    assert LLM_API_ID in {api.id for api in llm.async_get_apis(hass)}
    instance = await llm.async_get_api(hass, LLM_API_ID, _context())
    assert {t.name for t in instance.tools} == {
        "schlaue_antworten_frage", "schlaue_antworten_claude",
    }
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert LLM_API_ID not in {api.id for api in llm.async_get_apis(hass)}


async def test_question_goes_through_the_agents(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    await setup_entry(OPTIONS)
    agents.answers[PRIMARY] = "Der Mond ist 384.400 km entfernt."
    result = await _tool(hass, "schlaue_antworten_frage", {"frage": "Wie weit ist der Mond?"})
    assert result["antwort"] == "Der Mond ist 384.400 km entfernt."
    assert "Wie weit ist der Mond?" in agents.calls[0]["text"]


async def test_question_without_answer_is_an_error(
    hass: HomeAssistant, setup_entry: SetupEntry, agents: FakeAgents
) -> None:
    await setup_entry(OPTIONS)
    agents.answers[PRIMARY] = ""
    result = await _tool(hass, "schlaue_antworten_frage", {"frage": "Wie spät?"})
    assert "error" in result


async def test_claude_task_goes_to_the_phone(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    await setup_entry(OPTIONS)
    send = AsyncMock(return_value=BridgeReply(SendResult.SENT, session="brainstorm"))
    with patch(
        "custom_components.schlaue_antworten.claude_bridge.ClaudeBridge."
        "async_send_reply", send,
    ):
        result = await _tool(
            hass, "schlaue_antworten_claude",
            {"auftrag": "Prüfe das Log", "sitzung": "Brainstorm"},
        )
    assert result["ok"] and result["sitzung"] == "brainstorm"
    send.assert_awaited_once_with("Prüfe das Log", "alexa_app", "brainstorm")


async def test_claude_task_refusals_are_spoken_texts(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    """Without the bridge set up (default), the model hears why."""
    await setup_entry(OPTIONS)
    result = await _tool(hass, "schlaue_antworten_claude", {"auftrag": "Hallo Claude"})
    assert "error" in result and "eingerichtet" in result["error"]
