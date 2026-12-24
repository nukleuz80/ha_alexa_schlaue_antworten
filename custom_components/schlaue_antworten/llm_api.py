"""LLM API of Schlaue Antworten for voice satellites (e.g. Gemini Live).

A live voice model on an assist satellite has no web search and no access to
the Claude agents. This API hands both over: it answers knowledge and current
questions through the agent chain of Schlaue Antworten and passes tasks on to
the Claude bridge.
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    llm,
)
import voluptuous as vol

from .claude_bridge import SendResult
from .const import DOMAIN, PHONE_TARGET

if TYPE_CHECKING:
    from . import SchlaueAntwortenManager

_LOGGER = logging.getLogger(__name__)

LLM_API_ID = "schlaue_antworten"
MAX_QUESTION_LENGTH = 400
DEFAULT_DEVICE = "media_player.sprach_satellit"

SEND_TEXTS = {
    SendResult.SENT: (
        "Der Auftrag ist an Claude geschickt. Die Antwort kommt aufs Handy."
    ),
    SendResult.NOT_SET_UP: "Die Claude-Brücke ist nicht eingerichtet.",
    SendResult.OFF: "Die Claude-Brücke ist ausgeschaltet.",
    SendResult.NOT_ALLOWED: (
        "Claude darf von hier nicht angesprochen werden: In den Optionen muss "
        "die Alexa-App als Absender erlaubt sein."
    ),
    SendResult.BUSY: "Zu viele Aufträge an Claude, bitte gleich nochmal.",
    SendResult.UNREACHABLE: "Claude ist gerade nicht erreichbar.",
}


def _manager(hass: HomeAssistant) -> SchlaueAntwortenManager | None:
    """Return the loaded manager, None while the integration is not set up."""
    managers = hass.data.get(DOMAIN) or {}
    return next(iter(managers.values()), None)


def _device_key(hass: HomeAssistant, llm_context: llm.LLMContext) -> str:
    """Return a stable key for the satellite, named after its room."""
    area_name = ""
    if llm_context.device_id:
        device = dr.async_get(hass).async_get(llm_context.device_id)
        if device and device.area_id:
            area = ar.async_get(hass).async_get_area(device.area_id)
            area_name = area.name if area else ""
    slug = re.sub(r"[^a-z0-9]+", "_", area_name.lower()).strip("_")
    return f"media_player.{slug}" if slug else DEFAULT_DEVICE


class AskTool(llm.Tool):
    """Answer a knowledge or current question through the agent chain."""

    name = "schlaue_antworten_frage"
    description = (
        "Beantwortet Wissensfragen und aktuelle Fragen (Nachrichten, Sport, "
        "Wetter-Ausblick, Öffnungszeiten, Preise) mit Websuche. Nicht für "
        "Smart-Home-Befehle. Die Antwort ist kurz und für die Sprachausgabe "
        "geschrieben; sprich sie fast wörtlich nach."
    )
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=True
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "frage", description="Die Frage so, wie der Nutzer sie gestellt hat."
            ): cv.string,
        }
    )

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the tool."""
        self.hass = hass

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> dict[str, Any]:
        """Run the question through the answer engine."""
        manager = _manager(hass)
        question = " ".join(str(tool_input.tool_args.get("frage") or "").split())
        if manager is None or not question:
            return {"error": "Schlaue Antworten ist nicht bereit."}
        result = await manager.answers.async_answer(
            question[:MAX_QUESTION_LENGTH], _device_key(hass, llm_context)
        )
        if result.error or not result.text:
            return {"error": "Dazu habe ich gerade keine Antwort bekommen."}
        return {"antwort": result.text, "agent": result.agent}


class ClaudeTool(llm.Tool):
    """Hand a task to a Claude agent; the answer goes to the phone."""

    name = "schlaue_antworten_claude"
    description = (
        "Gibt eine Aufgabe an Claude, den Entwickler-Assistenten dieses Hauses "
        "(Home-Assistant-Konfiguration, Dashboards, Fehlersuche, Recherche, "
        "Entwicklung). Claude braucht Minuten; die Antwort kommt aufs Handy. "
        "Nur auf ausdrücklichen Wunsch des Nutzers benutzen."
    )
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=True
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "auftrag", description="Die Aufgabe, vollständig formuliert."
            ): cv.string,
            vol.Optional(
                "sitzung",
                description="Name eines Claude-Agenten, z. B. brainstorm; leer = aktive Sitzung.",
            ): cv.string,
        }
    )

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the tool."""
        self.hass = hass

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> dict[str, Any]:
        """Send the task over the bridge."""
        manager = _manager(hass)
        task = " ".join(str(tool_input.tool_args.get("auftrag") or "").split())
        if manager is None or not task:
            return {"error": "Schlaue Antworten ist nicht bereit."}
        session = str(tool_input.tool_args.get("sitzung") or "").strip().lower()
        reply = await manager.claude.async_send_reply(
            task, PHONE_TARGET, session or None
        )
        if reply.result is SendResult.UNKNOWN_SESSION:
            return {"error": f"Die Sitzung {session} gibt es nicht."}
        text = SEND_TEXTS.get(reply.result, "Das hat nicht geklappt.")
        if reply.result is SendResult.SENT:
            return {"ok": True, "hinweis": text, "sitzung": reply.session}
        return {"error": text}


class SchlaueAntwortenLlmAPI(llm.API):
    """LLM API with the answer chain and the Claude bridge."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the API."""
        super().__init__(hass=hass, id=LLM_API_ID, name="Schlaue Antworten")

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return the tools, plus a short house context for the model."""
        manager = _manager(self.hass)
        context = ""
        if manager is not None:
            device = _device_key(self.hass, llm_context)
            context = manager.answers.ha_context_summary(device)
        prompt = (
            "Für Wissensfragen und alles Aktuelle (Nachrichten, Sport, "
            "Öffnungszeiten, Preise) nutze schlaue_antworten_frage statt aus "
            "dem Gedächtnis zu raten. Aufgaben für Claude nur auf ausdrücklichen "
            "Wunsch mit schlaue_antworten_claude. "
        )
        if context:
            prompt += f"Kontext: {context}"
        return llm.APIInstance(
            api=self,
            api_prompt=prompt.strip(),
            llm_context=llm_context,
            tools=[AskTool(self.hass), ClaudeTool(self.hass)],
        )


def async_register_llm_api(hass: HomeAssistant) -> Callable[[], None]:
    """Register the LLM API and return its unregister function."""
    try:
        return llm.async_register_api(hass, SchlaueAntwortenLlmAPI(hass))
    except HomeAssistantError as err:
        _LOGGER.warning("Could not register the Schlaue Antworten LLM API: %s", err)
        return lambda: None
