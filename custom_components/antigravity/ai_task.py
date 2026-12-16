"""Antigravity AI Task entity platform for Home Assistant."""

from __future__ import annotations

import base64
import json
import logging
import math
from pathlib import Path
import re
from typing import Any, override
import uuid

import probatio

from homeassistant.components.ai_task import (
    AITaskEntity,
    AITaskEntityFeature,
    ChoiceAnswer,
    EvaluationAnswer,
    EvaluationQuestion,
    EvaluationTask,
    EvaluationTaskResult,
    GenDataTask,
    GenDataTaskResult,
    NoulAnswer,
    ScoreAnswer,
)
from homeassistant.components.conversation import (
    AssistantContent,
    ChatLog,
    SystemContent,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .acp_client import (
    ACPAuthRequiredError,
    ACPError,
    ACPSessionRecord,
    ACPTimeoutError,
    AntigravityACPClient,
)
from .binary_manager import AntigravityRuntime
from .const import (
    CONF_EFFORT,
    CONF_MODEL,
    CONF_TIMEOUT,
    CONF_WORKING_DIR,
    DEFAULT_EFFORT,
    DEFAULT_NAME,
    DEFAULT_TIMEOUT,
    DOMAIN,
)
from .llm_mcp_bridge import AntigravityLLMMCPBridge

_LOGGER = logging.getLogger(__name__)

EVALUATION_SYSTEM_PROMPT = (
    "You are a calibrated decision evaluator for Home Assistant. "
    "Assess the provided state and attachments strictly according to each question's instructions and criteria. "
    "Do not call external tools, run commands, or ask follow-up questions. "
    "Respond ONLY with a single raw, valid JSON object matching the requested schema, "
    "with no markdown code fences or explanatory text."
)


def _read_image_base64(path: Path) -> str:
    """Read and base64-encode an attachment off the event loop."""
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _render_structure_schema(
    structure: Any, chat_log: ChatLog
) -> str:
    """Serialize a task structure schema to OpenAPI JSON for prompt guidance."""
    try:
        schema_dict = probatio.to_openapi(
            structure,
            custom_serializer=(
                chat_log.llm_api.custom_serializer
                if chat_log.llm_api
                else llm.selector_serializer
            ),
            openapi_version="3.1.0",
        )
        return json.dumps(schema_dict, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(structure)


def _strip_markdown_fences(text: str) -> str:
    """Strip optional markdown code fences around JSON output."""
    cleaned = text.strip()
    match = re.match(r"^```[^\n]*\n(.*?)\n?```$", cleaned, re.DOTALL)
    if match:
        return match.group(1).strip()
    return cleaned


def _coerce_finite_float(value: Any, *, field_name: str) -> float:
    """Validate and coerce a JSON numeric field into a finite float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HomeAssistantError(
            f"Evaluation field '{field_name}' must be a number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result):
        raise HomeAssistantError(
            f"Evaluation field '{field_name}' must be finite, got {value}"
        )
    return result


def _build_evaluation_prompt(task: EvaluationTask) -> str:
    """Build a structured evaluation prompt for noul, choice, and score questions."""
    sections: list[str] = [f"Task: {task.name}"]

    if task.state is not None:
        state_text = (
            task.state
            if isinstance(task.state, str)
            else json.dumps(task.state, ensure_ascii=False)
        )
        sections.append(f"State:\n{state_text}")

    if task.attachments:
        sections.append(
            f"Attachments: {len(task.attachments)} image attachment(s) are included with this prompt."
        )

    question_lines: list[str] = []
    for question_id, question in task.questions.items():
        q_type = question["type"]
        instructions = question["instructions"]
        if q_type == "noul":
            question_lines.append(
                f"- Question ID `{question_id}` (type: `noul`):\n"
                f"  Instructions: {instructions}\n"
                '  Expected JSON: {"type": "noul", "noul": <float in [0.0, 1.0] for probability of yes>}'
            )
        elif q_type == "choice":
            criteria_lines = "\n".join(
                f"    - {json.dumps(opt)}: {desc}"
                for opt, desc in question["criteria"].items()
            )
            keys_desc = ", ".join(json.dumps(opt) for opt in question["criteria"])
            question_lines.append(
                f"- Question ID `{question_id}` (type: `choice`):\n"
                f"  Instructions: {instructions}\n"
                f"  Criteria options:\n{criteria_lines}\n"
                f'  Expected JSON: {{"type": "choice", "choice": <exact option key among {keys_desc}>, '
                f'"probabilities": {{<all keys {keys_desc}>: <non-negative float summing to 1.0>}}}}'
            )
        else:
            levels_lines = "\n".join(
                f"    - level {idx}: {desc}"
                for idx, desc in enumerate(question["criteria"])
            )
            num_levels = len(question["criteria"])
            question_lines.append(
                f"- Question ID `{question_id}` (type: `score`):\n"
                f"  Instructions: {instructions}\n"
                f"  Ordered levels (0..{num_levels - 1}):\n{levels_lines}\n"
                f'  Expected JSON: {{"type": "score", "probabilities": [<array of {num_levels} non-negative floats for levels 0..{num_levels - 1} summing to 1.0>]}}'
            )

    sections.append("Questions:\n" + "\n".join(question_lines))
    sections.append(
        "Respond ONLY with a single raw JSON object in the exact shape:\n"
        '{"answers": {"<question_id>": <answer object>, ...}}\n'
        "Use the exact question IDs listed above, with no markdown code fences or extra text."
    )
    return "\n\n".join(sections)


def _parse_choice_answer(
    question_id: str,
    raw_answer: dict[str, Any],
    criteria: dict[str, str],
) -> ChoiceAnswer:
    """Validate and normalize a choice evaluation answer."""
    expected_keys = list(criteria.keys())
    raw_probs = raw_answer.get("probabilities")
    if not isinstance(raw_probs, dict) or set(raw_probs) != set(expected_keys):
        raise HomeAssistantError(
            f"Evaluation answer '{question_id}.probabilities' must contain exact option keys {expected_keys}"
        )

    coerced: dict[str, float] = {}
    for opt in expected_keys:
        val = _coerce_finite_float(
            raw_probs[opt], field_name=f"{question_id}.probabilities[{opt!r}]"
        )
        if val < 0.0:
            raise HomeAssistantError(
                f"Evaluation probability '{question_id}.probabilities[{opt!r}]' must be >= 0"
            )
        coerced[opt] = val

    total = sum(coerced.values())
    if total <= 0.0:
        raise HomeAssistantError(
            f"Evaluation probabilities for '{question_id}' must sum to > 0"
        )
    probabilities = {opt: val / total for opt, val in coerced.items()}

    max_prob = max(probabilities.values())
    best_choice = max(expected_keys, key=lambda opt: probabilities[opt])
    raw_choice = raw_answer.get("choice")
    if raw_choice is not None:
        if not isinstance(raw_choice, str) or raw_choice not in probabilities:
            raise HomeAssistantError(
                f"Evaluation answer '{question_id}.choice' must be one of {expected_keys}, got {raw_choice!r}"
            )
        choice = (
            raw_choice
            if probabilities[raw_choice] >= max_prob - 1e-9
            else best_choice
        )
    else:
        choice = best_choice

    return ChoiceAnswer(choice=choice, probabilities=probabilities)


def _parse_score_answer(
    question_id: str,
    raw_answer: dict[str, Any],
    criteria: list[str],
) -> ScoreAnswer:
    """Validate and normalize a score evaluation answer."""
    num_levels = len(criteria)
    raw_probs = raw_answer.get("probabilities")
    if not isinstance(raw_probs, list) or len(raw_probs) != num_levels:
        raise HomeAssistantError(
            f"Evaluation answer '{question_id}.probabilities' must be a list of length {num_levels}"
        )

    coerced: list[float] = []
    for idx, raw_val in enumerate(raw_probs):
        val = _coerce_finite_float(
            raw_val, field_name=f"{question_id}.probabilities[{idx}]"
        )
        if val < 0.0:
            raise HomeAssistantError(
                f"Evaluation probability '{question_id}.probabilities[{idx}]' must be >= 0"
            )
        coerced.append(val)

    total = sum(coerced)
    if total <= 0.0:
        raise HomeAssistantError(
            f"Evaluation probabilities for '{question_id}' must sum to > 0"
        )
    probabilities = [val / total for val in coerced]
    score = sum(index * prob for index, prob in enumerate(probabilities))
    return ScoreAnswer(score=score, probabilities=probabilities)


def _parse_evaluation_response(
    output_text: str, questions: dict[str, EvaluationQuestion]
) -> EvaluationTaskResult:
    """Parse and validate JSON evaluation answers returned by Antigravity ACP."""
    cleaned_text = _strip_markdown_fences(output_text)
    try:
        parsed = json.loads(cleaned_text)
    except json.JSONDecodeError as err:
        _LOGGER.error(
            "Failed to parse JSON evaluation output from Antigravity ACP: %s",
            output_text,
        )
        raise HomeAssistantError(
            f"Failed to parse evaluation JSON from Antigravity response: {output_text}"
        ) from err

    if not isinstance(parsed, dict):
        raise HomeAssistantError(
            f"Evaluation response must be a JSON object, got {type(parsed).__name__}"
        )

    if (
        "answers" in parsed
        and isinstance(parsed["answers"], dict)
        and ("answers" not in questions or set(parsed["answers"]) == set(questions))
    ):
        raw_answers = parsed["answers"]
    else:
        raw_answers = parsed

    expected_ids = set(questions)
    actual_ids = set(raw_answers)
    missing_ids = expected_ids - actual_ids
    extra_ids = actual_ids - expected_ids
    if missing_ids or extra_ids:
        raise HomeAssistantError(
            f"Evaluation response question mismatch (missing={sorted(missing_ids)}, unexpected={sorted(extra_ids)})"
        )

    answers: dict[str, EvaluationAnswer] = {}
    for question_id, question in questions.items():
        raw_answer = raw_answers[question_id]
        if not isinstance(raw_answer, dict):
            raise HomeAssistantError(
                f"Evaluation answer for '{question_id}' must be an object, got {type(raw_answer).__name__}"
            )

        expected_type = question["type"]
        if "type" in raw_answer and raw_answer["type"] != expected_type:
            raise HomeAssistantError(
                f"Evaluation answer '{question_id}.type' expected '{expected_type}', got {raw_answer['type']!r}"
            )

        if expected_type == "noul":
            if "noul" not in raw_answer:
                raise HomeAssistantError(
                    f"Evaluation answer '{question_id}' missing 'noul' probability"
                )
            prob = _coerce_finite_float(
                raw_answer["noul"], field_name=f"{question_id}.noul"
            )
            if not 0.0 <= prob <= 1.0:
                raise HomeAssistantError(
                    f"Evaluation probability '{question_id}.noul' must be between 0.0 and 1.0, got {prob}"
                )
            answers[question_id] = NoulAnswer(noul=prob)
        elif expected_type == "choice":
            answers[question_id] = _parse_choice_answer(
                question_id, raw_answer, question["criteria"]
            )
        else:
            answers[question_id] = _parse_score_answer(
                question_id, raw_answer, question["criteria"]
            )

    return EvaluationTaskResult(answers=answers)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Antigravity AI Task from a config entry."""
    async_add_entities([AntigravityAITaskEntity(hass, config_entry)])


class AntigravityAITaskEntity(AITaskEntity):
    """Antigravity AI Task entity powered by Agent Client Protocol (ACP)."""

    _attr_has_entity_name = True
    _attr_name = DEFAULT_NAME
    _attr_supported_features = (
        AITaskEntityFeature.GENERATE_DATA
        | AITaskEntityFeature.EVALUATE
        | AITaskEntityFeature.SUPPORT_ATTACHMENTS
    )

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the AI Task entity."""
        self.hass = hass
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_ai_task"

    async def _async_prepare_image_blocks(
        self, attachments: list[Any] | None
    ) -> list[dict[str, Any]]:
        """Validate and base64-encode image attachments for ACP."""
        image_blocks: list[dict[str, Any]] = []
        for attachment in attachments or []:
            mime_type = attachment.mime_type.partition(";")[0].strip().lower()
            if mime_type == "image/jpg":
                mime_type = "image/jpeg"
            if not mime_type.startswith("image/"):
                raise HomeAssistantError(
                    f"Antigravity ACP only supports image attachments; received {attachment.mime_type}"
                )
            try:
                encoded = await self.hass.async_add_executor_job(
                    _read_image_base64, attachment.path
                )
            except OSError as err:
                raise HomeAssistantError(
                    f"Unable to read attachment {attachment.path}: {err}"
                ) from err
            image_blocks.append(
                {
                    "type": "image",
                    "data": encoded,
                    "mimeType": mime_type,
                }
            )
        return image_blocks

    async def _async_run_acp_prompt(
        self,
        *,
        prompt_text: str,
        system_prompt: str | None,
        image_blocks: list[dict[str, Any]],
        llm_api: llm.APIInstance | None = None,
        bridge_prefix: str | None = None,
    ) -> str:
        """Start ACP if needed, run a scoped prompt turn, and return collected text."""
        entry_data = self.hass.data[DOMAIN][self.entry.entry_id]
        runtime: AntigravityRuntime = entry_data["runtime"]
        acp_client: AntigravityACPClient = entry_data["acp_client"]
        llm_bridge: AntigravityLLMMCPBridge = entry_data["llm_bridge"]

        options = self.entry.options or {}
        model = options.get(CONF_MODEL)
        effort = options.get(CONF_EFFORT, DEFAULT_EFFORT)
        timeout = float(options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
        cwd = runtime.get_default_working_dir(options.get(CONF_WORKING_DIR))

        bridge_key: str | None = None
        mcp_servers: list[dict[str, Any]] = []
        session: ACPSessionRecord | None = None

        try:
            await acp_client.async_ensure_started()

            full_prompt = prompt_text
            if system_prompt and not acp_client.supports_system_prompt_append:
                full_prompt = f"[System Instructions]\n{system_prompt}\n\n{full_prompt}"

            prompt_blocks: list[dict[str, Any]] = [
                {"type": "text", "text": full_prompt},
                *image_blocks,
            ]

            if llm_api is not None:
                prefix = bridge_prefix or "aitask"
                bridge_key = f"{prefix}_{uuid.uuid4().hex[:8]}"
                llm_bridge.bind(bridge_key, llm_api)
                mcp_servers = [llm_bridge.get_mcp_server_config(bridge_key)]

            session = await acp_client.async_create_session(
                cwd=cwd,
                mcp_servers=mcp_servers,
                system_prompt_append=system_prompt,
                model=model,
                effort=effort,
            )

            chunks: list[str] = []
            async for chunk in acp_client.async_prompt_stream(
                session, prompt_blocks, timeout=timeout
            ):
                if chunk.kind == "text" and chunk.text:
                    chunks.append(chunk.text)
            return "".join(chunks).strip()

        except ACPAuthRequiredError as err:
            _LOGGER.error("Antigravity ACP authentication required: %s", err)
            raise HomeAssistantError(
                "Antigravity ACP requires authentication. Set a Gemini API key in "
                "Antigravity integration options or run `agy acp --login` in the "
                "configured storage home."
            ) from err
        except ACPTimeoutError as err:
            _LOGGER.error("Antigravity ACP task timed out after %ss", timeout)
            raise HomeAssistantError(str(err)) from err
        except ACPError as err:
            _LOGGER.error("Antigravity ACP task failed: %s", err)
            raise HomeAssistantError(str(err)) from err
        finally:
            if bridge_key is not None:
                llm_bridge.unbind(bridge_key)
            if session is not None:
                await acp_client.async_close_session(session.session_id)

    @override
    async def _async_generate_data(
        self,
        task: GenDataTask,
        chat_log: ChatLog,
    ) -> GenDataTaskResult:
        """Execute an AI Task using a scoped ACP session."""
        prompt_parts: list[str] = []
        if task.instructions:
            prompt_parts.append(task.instructions)
        if task.structure is not None:
            schema_json = _render_structure_schema(task.structure, chat_log)
            prompt_parts.append(
                "You must respond ONLY with a raw, valid JSON object matching this JSON Schema:\n"
                f"{schema_json}\n"
                "Do not wrap the output in markdown code fences or include any explanatory text."
            )

        system_prompt: str | None = None
        if (
            chat_log.content
            and isinstance(chat_log.content[0], SystemContent)
            and chat_log.content[0].content
        ):
            system_prompt = chat_log.content[0].content

        image_blocks = await self._async_prepare_image_blocks(task.attachments)
        output_text = await self._async_run_acp_prompt(
            prompt_text="\n\n".join(prompt_parts),
            system_prompt=system_prompt,
            image_blocks=image_blocks,
            llm_api=chat_log.llm_api,
            bridge_prefix=f"aitask_{chat_log.conversation_id}",
        )

        chat_log.async_add_assistant_content_without_tools(
            AssistantContent(agent_id=self.entity_id, content=output_text)
        )

        if not task.structure:
            return GenDataTaskResult(
                conversation_id=chat_log.conversation_id,
                data=output_text,
            )

        cleaned_text = _strip_markdown_fences(output_text)
        try:
            parsed_data = json.loads(cleaned_text)
        except json.JSONDecodeError as err:
            _LOGGER.error(
                "Failed to parse JSON output from Antigravity ACP: %s", output_text
            )
            raise HomeAssistantError(
                f"Failed to parse structured JSON from Antigravity response: {output_text}"
            ) from err

        if callable(task.structure):
            try:
                validated_data = task.structure(parsed_data)
            except Exception as err:  # noqa: BLE001
                raise HomeAssistantError(
                    f"Antigravity structured response failed schema validation: {err}"
                ) from err
        else:
            validated_data = parsed_data

        return GenDataTaskResult(
            conversation_id=chat_log.conversation_id,
            data=validated_data,
        )

    @override
    async def _async_evaluate(self, task: EvaluationTask) -> EvaluationTaskResult:
        """Evaluate structured questions against state and image attachments."""
        image_blocks = await self._async_prepare_image_blocks(task.attachments)
        prompt_text = _build_evaluation_prompt(task)
        output_text = await self._async_run_acp_prompt(
            prompt_text=prompt_text,
            system_prompt=EVALUATION_SYSTEM_PROMPT,
            image_blocks=image_blocks,
        )
        return _parse_evaluation_response(output_text, task.questions)
