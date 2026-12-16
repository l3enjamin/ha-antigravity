"""Conversation entity platform for Antigravity ACP & Assist/Wyoming pipelines."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import logging
from typing import Any, Literal, override

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent, llm
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .acp_client import (
    ACPAuthRequiredError,
    ACPError,
    ACPTimeoutError,
    AntigravityACPClient,
)
from .binary_manager import AntigravityRuntime
from .const import (
    CONF_EFFORT,
    CONF_LLM_HASS_API,
    CONF_MODEL,
    CONF_SYSTEM_PROMPT,
    CONF_TIMEOUT,
    CONF_WORKING_DIR,
    DEFAULT_CONVERSATION_NAME,
    DEFAULT_EFFORT,
    DEFAULT_TIMEOUT,
    DEFAULT_VOICE_PROMPT,
    DOMAIN,
)
from .llm_mcp_bridge import AntigravityLLMMCPBridge

_LOGGER = logging.getLogger(__name__)


def normalize_llm_hass_api(
    hass: HomeAssistant, raw_value: Any
) -> str | list[str] | None:
    """Resolve configured HA LLM API selection, defaulting to Assist when unset."""
    if raw_value is None:
        if any(api.id == llm.LLM_API_ASSIST for api in llm.async_get_apis(hass)):
            return [llm.LLM_API_ASSIST]
        return None
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        return stripped or None
    if isinstance(raw_value, list):
        cleaned = [str(item) for item in raw_value if item]
        return cleaned or None
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Antigravity conversation entity from a config entry."""
    async_add_entities([AntigravityConversationEntity(hass, config_entry)])


class AntigravityConversationEntity(conversation.ConversationEntity):
    """Streaming Home Assistant ConversationEntity backed by `agy acp`."""

    _attr_has_entity_name = True
    _attr_name = DEFAULT_CONVERSATION_NAME
    _attr_supports_streaming = True

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the conversation entity."""
        self.hass = hass
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_conversation"

        options = entry.options or {}
        raw_apis = options.get(CONF_LLM_HASS_API)
        if normalize_llm_hass_api(hass, raw_apis):
            self._attr_supported_features = (
                conversation.ConversationEntityFeature.CONTROL
            )

    @property
    @override
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Support all languages for Assist and Wyoming pipelines."""
        return MATCH_ALL

    @override
    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Process a conversation turn via ACP and stream chunks into ChatLog."""
        options = self.entry.options or {}
        llm_hass_api = normalize_llm_hass_api(
            self.hass, options.get(CONF_LLM_HASS_API)
        )
        system_prompt = options.get(CONF_SYSTEM_PROMPT) or DEFAULT_VOICE_PROMPT

        try:
            await chat_log.async_provide_llm_data(
                user_input.as_llm_context(DOMAIN),
                llm_hass_api,
                system_prompt,
                user_input.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            return err.as_conversation_result()

        rendered_system_prompt: str | None = None
        if (
            chat_log.content
            and isinstance(chat_log.content[0], conversation.SystemContent)
            and chat_log.content[0].content
        ):
            rendered_system_prompt = chat_log.content[0].content

        entry_data = self.hass.data[DOMAIN][self.entry.entry_id]
        runtime: AntigravityRuntime = entry_data["runtime"]
        acp_client: AntigravityACPClient = entry_data["acp_client"]
        llm_bridge: AntigravityLLMMCPBridge = entry_data["llm_bridge"]

        model = options.get(CONF_MODEL)
        effort = options.get(CONF_EFFORT, DEFAULT_EFFORT)
        timeout = float(options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
        cwd = runtime.get_default_working_dir(options.get(CONF_WORKING_DIR))

        bridge_key = chat_log.conversation_id
        mcp_servers: list[dict[str, Any]] = []

        try:
            await acp_client.async_ensure_started()
            if chat_log.llm_api is not None:
                llm_bridge.bind(bridge_key, chat_log.llm_api)
                mcp_servers = [llm_bridge.get_mcp_server_config(bridge_key)]
            else:
                llm_bridge.unbind(bridge_key)

            session, created = await acp_client.async_get_or_create_conversation_session(
                chat_log.conversation_id,
                cwd=cwd,
                mcp_servers=mcp_servers,
                system_prompt_append=rendered_system_prompt,
                model=model,
                effort=effort,
            )

            prompt_text = user_input.text
            if (
                created
                and rendered_system_prompt
                and not acp_client.supports_system_prompt_append
            ):
                prompt_text = f"[System Instructions]\n{rendered_system_prompt}\n\n{prompt_text}"

            prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]

            async def _delta_stream() -> AsyncGenerator[
                conversation.AssistantContentDeltaDict
            ]:
                yield {"role": "assistant"}
                has_text = False
                async for chunk in acp_client.async_prompt_stream(
                    session, prompt_blocks, timeout=timeout
                ):
                    if chunk.kind == "text" and chunk.text:
                        has_text = True
                        yield {"content": chunk.text}
                    elif chunk.kind == "thought" and chunk.text:
                        yield {"thinking_content": chunk.text}
                if not has_text:
                    yield {"content": ""}

            async for _ in chat_log.async_add_delta_content_stream(
                self.entity_id, _delta_stream()
            ):
                pass

        except ACPAuthRequiredError as err:
            if not acp_client.has_conversation_session(bridge_key):
                llm_bridge.unbind(bridge_key)
            _LOGGER.error("Antigravity ACP authentication required: %s", err)
            chat_log.async_add_error(self.entity_id, err)
            return self._error_result(
                user_input.language,
                chat_log.conversation_id,
                "Antigravity is not authenticated yet. Configure a Gemini API key in integration options or sign in on the host.",
            )
        except ACPTimeoutError as err:
            if not acp_client.has_conversation_session(bridge_key):
                llm_bridge.unbind(bridge_key)
            _LOGGER.warning("Antigravity conversation turn timed out: %s", err)
            chat_log.async_add_error(self.entity_id, err)
            return self._error_result(
                user_input.language,
                chat_log.conversation_id,
                "Sorry, Antigravity timed out while working on that request.",
            )
        except ACPError as err:
            if not acp_client.has_conversation_session(bridge_key):
                llm_bridge.unbind(bridge_key)
            _LOGGER.error("Antigravity conversation error: %s", err)
            chat_log.async_add_error(self.entity_id, err)
            return self._error_result(
                user_input.language,
                chat_log.conversation_id,
                f"Sorry, Antigravity ran into an error: {err}",
            )

        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    @staticmethod
    def _error_result(
        language: str, conversation_id: str, message: str
    ) -> conversation.ConversationResult:
        """Build a spoken IntentResponse error for Assist / Wyoming pipelines."""
        intent_response = intent.IntentResponse(language=language)
        intent_response.async_set_error(
            intent.IntentResponseErrorCode.UNKNOWN,
            message,
        )
        return conversation.ConversationResult(
            response=intent_response,
            conversation_id=conversation_id,
        )
