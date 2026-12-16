"""Native asyncio JSON-RPC 2.0 client for Antigravity Agent Client Protocol (ACP)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import json
import logging
import time
from typing import Any, Literal

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .binary_manager import AntigravityRuntime

_LOGGER = logging.getLogger(__name__)

ACP_LINE_LIMIT = 16 * 1024 * 1024  # 16 MiB
MAX_CONVERSATION_SESSIONS = 32


class ACPError(HomeAssistantError):
    """Base error raised by the Antigravity ACP client."""


class ACPAuthRequiredError(ACPError):
    """Raised when `agy acp` requires authentication before creating a session."""


class ACPTimeoutError(ACPError):
    """Raised when an ACP request or prompt turn exceeds its timeout."""


@dataclass(slots=True)
class ACPChunk:
    """Streaming chunk or event emitted during an ACP prompt turn."""

    kind: Literal["text", "thought", "tool_call", "tool_call_update"]
    text: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ACPSessionRecord:
    """Metadata and concurrency lock for an active ACP session."""

    session_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    config_options: list[dict[str, Any]] = field(default_factory=list)
    has_llm_bridge: bool = False
    system_prompt_hash: str = ""
    last_used: float = field(default_factory=time.monotonic)


def _extract_update_text(update: dict[str, Any]) -> str:
    """Extract text delta from an ACP session/update payload."""
    content = update.get("content")
    if isinstance(content, dict):
        if content.get("type", "text") == "text":
            return str(content.get("text") or "")
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type", "text") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    if isinstance(content, str):
        return content
    text = update.get("text")
    return str(text) if isinstance(text, str) else ""


def _hash_text(value: str | None) -> str:
    """Return a short hash for comparing session configuration stability."""
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:16]


_LOWEST_TIER_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("hydrogen", 0),
    ("flash-lite", 1),
    ("flash_lite", 1),
    ("nano", 1),
    ("lite", 2),
    ("mini", 2),
    ("haiku", 2),
    ("flash", 3),
    ("low", 4),
    ("carbon", 10),
    ("sonnet", 11),
    ("medium", 12),
    ("neon", 20),
    ("opus", 21),
    ("orchestrator", 22),
    ("pro", 23),
    ("ultra", 24),
    ("high", 25),
)


def _extract_model_options(
    config_options: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Extract normalized model {value, name} options from ACP configOptions."""
    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        opt_id = str(opt.get("id") or "")
        category = str(opt.get("category") or "").lower()
        if opt_id == "model" or category == "model":
            raw_options = opt.get("options")
            if not isinstance(raw_options, list):
                return []
            extracted: list[dict[str, str]] = []
            for item in raw_options:
                if not isinstance(item, dict):
                    continue
                val = str(item.get("value") or "").strip()
                if not val:
                    continue
                name = str(item.get("name") or val).strip()
                extracted.append({"value": val, "name": name})
            return extracted
    return []


def _pick_lowest_tier_model(
    model_options: list[dict[str, str]],
    *,
    exclude: str | None = None,
) -> str | None:
    """Select the lowest-tier available model ID from ACP model options."""
    candidates = [
        opt["value"]
        for opt in model_options
        if opt.get("value") and opt["value"] != exclude
    ]
    if not candidates:
        return None

    def _tier_score(model_id: str) -> tuple[int, int]:
        lowered = model_id.lower()
        best_rank = 15
        for keyword, rank in _LOWEST_TIER_KEYWORDS:
            if keyword in lowered:
                best_rank = min(best_rank, rank)
        # Prefer later items on tie since providers often list flagship -> lighter
        return (best_rank, -candidates.index(model_id))

    return min(candidates, key=_tier_score)


class AntigravityACPClient:
    """Persistent bidirectional JSON-RPC 2.0 stdio client for `agy acp --stdio`."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: AntigravityRuntime,
        approval_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        *,
        sandbox: bool = False,
        auto_approve: bool = False,
        on_session_evicted: Callable[[str], None] | None = None,
        on_model_unavailable: Callable[[str, str | None], Awaitable[None] | None] | None = None,
    ) -> None:
        """Initialize the ACP client."""
        self.hass = hass
        self.runtime = runtime
        self._approval_handler = approval_handler
        self._sandbox = sandbox
        self._auto_approve = auto_approve
        self._on_session_evicted = on_session_evicted
        self._on_model_unavailable = on_model_unavailable

        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()

        self._next_id = 1
        self._initialized = False
        self._closing = False
        self.agent_capabilities: dict[str, Any] = {}
        self.agent_info: dict[str, Any] = {}
        self.available_models: list[dict[str, str]] = []

        self._pending_requests: dict[int | str, asyncio.Future[Any]] = {}
        self._session_queues: dict[str, asyncio.Queue[ACPChunk | None]] = {}
        self._conversation_sessions: dict[str, ACPSessionRecord] = {}
        self._permission_tasks: set[asyncio.Task[None]] = set()

    def has_conversation_session(self, conversation_id: str) -> bool:
        """Return whether a cached ACP session exists for conversation_id."""
        return conversation_id in self._conversation_sessions

    def _notify_session_evicted(self, conversation_id: str) -> None:
        """Invoke eviction callback safely for a removed conversation session."""
        if self._on_session_evicted is None:
            return
        with suppress(Exception):
            self._on_session_evicted(conversation_id)

    def _clear_conversation_sessions(self) -> None:
        """Clear cached conversation sessions and notify eviction listeners."""
        evicted_keys = list(self._conversation_sessions)
        self._conversation_sessions.clear()
        for key in evicted_keys:
            self._notify_session_evicted(key)

    @property
    def is_running(self) -> bool:
        """Return whether the ACP subprocess is alive and initialized."""
        return (
            self._process is not None
            and self._process.returncode is None
            and self._initialized
        )

    @property
    def supports_system_prompt_append(self) -> bool:
        """Return whether the agent supports `_meta.antigravity.systemPrompt.append`."""
        return bool(
            self.agent_capabilities.get("_meta", {})
            .get("antigravity", {})
            .get("systemPrompt", {})
            .get("append", False)
        )

    @property
    def supports_close_session(self) -> bool:
        """Return whether the agent advertises `session/close`."""
        caps = (
            self.agent_capabilities.get("sessionCapabilities")
            or self.agent_capabilities.get("session_capabilities")
            or {}
        )
        return isinstance(caps, dict) and "close" in caps

    async def async_ensure_started(self) -> None:
        """Start and initialize `agy acp --stdio` if not already running."""
        if self.is_running:
            return

        async with self._start_lock:
            if self.is_running:
                return

            await self._async_cleanup_process()
            self._closing = False
            await self.runtime.async_prepare_dirs()

            args = self.runtime.build_acp_args(
                sandbox=self._sandbox,
                auto_approve=self._auto_approve,
            )
            env = self.runtime.get_env()
            bin_path = self.runtime.binary_path

            _LOGGER.debug("Starting Antigravity ACP server: %s %s", bin_path, " ".join(args))
            try:
                proc = await asyncio.create_subprocess_exec(
                    bin_path,
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    limit=ACP_LINE_LIMIT,
                )
            except OSError as err:
                raise ACPError(f"Failed to start Antigravity ACP binary '{bin_path}': {err}") from err

            self._process = proc
            self._reader_task = asyncio.create_task(
                self._reader_loop(proc), name="antigravity_acp_reader"
            )
            self._stderr_task = asyncio.create_task(
                self._stderr_loop(proc), name="antigravity_acp_stderr"
            )

            try:
                init_result = await self._send_request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {
                            "name": "home-assistant-antigravity",
                            "version": "2.0.0",
                        },
                    },
                    timeout=20.0,
                )
            except Exception:
                await self._async_cleanup_process()
                raise

            self.agent_capabilities = dict(init_result.get("agentCapabilities") or {})
            self.agent_info = dict(init_result.get("agentInfo") or {})
            self._initialized = True
            _LOGGER.info(
                "Connected to Antigravity ACP Server %s",
                self.agent_info.get("version", "unknown"),
            )

    async def async_close(self) -> None:
        """Cleanly shut down the ACP client and subprocess."""
        async with self._start_lock:
            self._closing = True
            await self._async_cleanup_process()

    async def _async_cleanup_process(self) -> None:
        """Terminate subprocess and cancel internal tasks and waiters."""
        self._initialized = False
        self._clear_conversation_sessions()

        for task in list(self._permission_tasks):
            task.cancel()
        if self._permission_tasks:
            await asyncio.gather(*self._permission_tasks, return_exceptions=True)
        self._permission_tasks.clear()

        proc = self._process
        self._process = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                with suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except TimeoutError:
                        with suppress(ProcessLookupError):
                            proc.kill()
                        await proc.wait()

        for task_attr in ("_reader_task", "_stderr_task"):
            task = getattr(self, task_attr)
            setattr(self, task_attr, None)
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        self._fail_pending_waiters(ACPError("Antigravity ACP connection closed"))

    def _fail_pending_waiters(self, error: BaseException) -> None:
        """Fail all outstanding RPC futures and unblock active stream queues."""
        for req_id, future in list(self._pending_requests.items()):
            self._pending_requests.pop(req_id, None)
            if not future.done():
                future.set_exception(error)

        for queue in list(self._session_queues.values()):
            queue.put_nowait(None)

    async def _reader_loop(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously read JSON-RPC lines from ACP stdout."""
        if proc.stdout is None:
            return

        try:
            while True:
                line_bytes = await proc.stdout.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    _LOGGER.debug("Ignoring non-JSON line from agy acp: %s", line[:200])
                    continue
                if isinstance(msg, dict):
                    self._handle_incoming_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            if not self._closing:
                _LOGGER.error("Antigravity ACP stdout reader error: %s", err)
        finally:
            if self._process is proc:
                self._initialized = False
                self._clear_conversation_sessions()
                if not self._closing:
                    _LOGGER.warning("Antigravity ACP subprocess exited unexpectedly")
                self._fail_pending_waiters(
                    ACPError("Antigravity ACP subprocess terminated unexpectedly")
                )

    async def _stderr_loop(self, proc: asyncio.subprocess.Process) -> None:
        """Drain stderr continuously to prevent pipe deadlocks."""
        if proc.stderr is None:
            return

        try:
            while True:
                line_bytes = await proc.stderr.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").rstrip()
                if line:
                    _LOGGER.debug("agy acp stderr: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("agy acp stderr reader stopped: %s", err)

    def _handle_incoming_message(self, msg: dict[str, Any]) -> None:
        """Route incoming JSON-RPC responses, notifications, and server requests."""
        if "id" in msg and "method" not in msg:
            req_id = msg["id"]
            future = self._pending_requests.pop(req_id, None)
            if future is None or future.done():
                return

            if (err := msg.get("error")) is not None:
                if isinstance(err, dict):
                    code = err.get("code")
                    message = str(err.get("message") or "Unknown ACP error")
                else:
                    code = None
                    message = str(err)
                if code == -32000 and "auth" in message.lower():
                    future.set_exception(
                        ACPAuthRequiredError(
                            f"Antigravity authentication required: {message}"
                        )
                    )
                else:
                    future.set_exception(ACPError(f"ACP error ({code}): {message}"))
                return

            future.set_result(msg.get("result") or {})
            return

        method = msg.get("method")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if method == "session/update":
            session_id = params.get("sessionId")
            queue = (
                self._session_queues.get(session_id)
                if isinstance(session_id, str)
                else None
            )
            if queue is None:
                return
            update = params.get("update")
            if not isinstance(update, dict):
                return
            kind = update.get("sessionUpdate") or update.get("type")
            if kind == "agent_message_chunk":
                text = _extract_update_text(update)
                if text:
                    queue.put_nowait(ACPChunk(kind="text", text=text, raw=update))
            elif kind == "agent_thought_chunk":
                text = _extract_update_text(update)
                if text:
                    queue.put_nowait(ACPChunk(kind="thought", text=text, raw=update))
            elif kind in ("tool_call", "tool_call_update"):
                queue.put_nowait(ACPChunk(kind=kind, raw=update))
            return

        if method == "session/request_permission" and "id" in msg:
            task = asyncio.create_task(
                self._handle_permission_request(msg["id"], params),
                name=f"antigravity_perm_{msg['id']}",
            )
            self._permission_tasks.add(task)
            task.add_done_callback(self._permission_tasks.discard)
            return

        if "id" in msg and method:
            task = asyncio.create_task(
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {
                            "code": -32601,
                            "message": f"Method not implemented by Home Assistant ACP client: {method}",
                        },
                    }
                ),
                name=f"antigravity_unhandled_{msg['id']}",
            )
            self._permission_tasks.add(task)
            task.add_done_callback(self._permission_tasks.discard)

    async def _handle_permission_request(
        self, req_id: Any, params: dict[str, Any]
    ) -> None:
        """Run approval handler without blocking reader loop and return outcome."""
        try:
            outcome = await self._approval_handler(params)
        except asyncio.CancelledError:
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Permission handler error (failing closed): %s", err)
            outcome = {"outcome": "cancelled"}

        with suppress(Exception):
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": outcome},
                }
            )

    async def _send_json(self, payload: dict[str, Any]) -> None:
        """Write a single JSON-RPC NDJSON frame to ACP stdin."""
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise ACPError("Antigravity ACP stdin is not available")

        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            if proc.stdin.is_closing():
                raise ACPError("Antigravity ACP stdin closed")
            try:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as err:
                raise ACPError(f"Failed writing to Antigravity ACP stdin: {err}") from err

    async def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        """Send a JSON-RPC request and await its response."""
        req_id = self._next_id
        self._next_id += 1

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_requests[req_id] = future

        try:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as err:
            raise ACPTimeoutError(
                f"ACP request '{method}' timed out after {timeout}s"
            ) from err
        finally:
            self._pending_requests.pop(req_id, None)

    async def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        """Send a JSON-RPC notification (no id)."""
        await self._send_json(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
            }
        )

    async def async_create_session(
        self,
        *,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
        system_prompt_append: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> ACPSessionRecord:
        """Create a new ACP session and apply optional model/effort config options."""
        await self.async_ensure_started()

        params: dict[str, Any] = {
            "cwd": cwd,
            "mcpServers": mcp_servers or [],
        }
        if system_prompt_append and self.supports_system_prompt_append:
            params["_meta"] = {
                "antigravity": {
                    "systemPrompt": {"append": system_prompt_append},
                }
            }

        result = await self._send_request("session/new", params, timeout=30.0)
        session_id = str(result.get("sessionId") or "")
        if not session_id:
            raise ACPError("ACP session/new response did not include sessionId")

        config_options = list(result.get("configOptions") or [])
        extracted_models = _extract_model_options(config_options)
        if extracted_models:
            self.available_models = extracted_models

        await self._async_apply_config_options(
            session_id, config_options, model=model, effort=effort
        )

        return ACPSessionRecord(
            session_id=session_id,
            config_options=config_options,
            has_llm_bridge=bool(mcp_servers),
            system_prompt_hash=_hash_text(system_prompt_append),
        )

    async def async_get_available_models(self, *, cwd: str) -> list[dict[str, str]]:
        """Return cached ACP model options, probing a temporary session if needed."""
        if self.available_models:
            return list(self.available_models)

        try:
            await self.async_ensure_started()
            result = await self._send_request(
                "session/new",
                {"cwd": cwd, "mcpServers": []},
                timeout=15.0,
            )
        except ACPError as err:
            _LOGGER.debug("Could not query ACP models: %s", err)
            return []

        session_id = str(result.get("sessionId") or "")
        config_options = list(result.get("configOptions") or [])
        extracted_models = _extract_model_options(config_options)
        if extracted_models:
            self.available_models = extracted_models
        if session_id:
            await self.async_close_session(session_id)
        return list(self.available_models)

    async def _async_notify_model_unavailable(
        self, requested_model: str, fallback_model: str | None
    ) -> None:
        """Invoke the unavailable-model callback safely."""
        if self._on_model_unavailable is None:
            return
        with suppress(Exception):
            res = self._on_model_unavailable(requested_model, fallback_model)
            if asyncio.iscoroutine(res):
                await res

    async def _async_apply_config_options(
        self,
        session_id: str,
        config_options: list[dict[str, Any]],
        *,
        model: str | None,
        effort: str | None,
    ) -> None:
        """Apply configured model (with lowest-tier fallback) and reasoning effort."""
        if not config_options or (not model and not effort):
            return

        model_options = _extract_model_options(config_options)
        valid_model_ids = {opt["value"] for opt in model_options}

        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            opt_id = str(opt.get("id") or "")
            category = str(opt.get("category") or "").lower()
            if not opt_id:
                continue

            if model and (opt_id == "model" or category == "model"):
                requested_model = str(model).strip()
                if valid_model_ids and requested_model not in valid_model_ids:
                    fallback_model = _pick_lowest_tier_model(
                        model_options, exclude=requested_model
                    )
                    _LOGGER.warning(
                        "Configured Antigravity model '%s' is unavailable; falling back to '%s'",
                        requested_model,
                        fallback_model,
                    )
                    await self._async_notify_model_unavailable(
                        requested_model, fallback_model
                    )
                    if fallback_model:
                        with suppress(ACPError):
                            await self._send_request(
                                "session/set_config_option",
                                {
                                    "sessionId": session_id,
                                    "configId": opt_id,
                                    "value": fallback_model,
                                },
                                timeout=10.0,
                            )
                    continue

                try:
                    await self._send_request(
                        "session/set_config_option",
                        {
                            "sessionId": session_id,
                            "configId": opt_id,
                            "value": requested_model,
                        },
                        timeout=10.0,
                    )
                except ACPError as err:
                    fallback_model = _pick_lowest_tier_model(
                        model_options, exclude=requested_model
                    )
                    _LOGGER.warning(
                        "Failed setting ACP model '%s' (%s); falling back to '%s'",
                        requested_model,
                        err,
                        fallback_model,
                    )
                    await self._async_notify_model_unavailable(
                        requested_model, fallback_model
                    )
                    if fallback_model:
                        with suppress(ACPError):
                            await self._send_request(
                                "session/set_config_option",
                                {
                                    "sessionId": session_id,
                                    "configId": opt_id,
                                    "value": fallback_model,
                                },
                                timeout=10.0,
                            )
                continue

            if effort and (
                opt_id in ("effort", "reasoning_effort", "thought_level")
                or category in ("thought_level", "reasoning_effort", "effort")
            ):
                target_value = str(effort)
                try:
                    await self._send_request(
                        "session/set_config_option",
                        {
                            "sessionId": session_id,
                            "configId": opt_id,
                            "value": target_value,
                        },
                        timeout=10.0,
                    )
                except ACPError as err:
                    _LOGGER.warning(
                        "Failed setting ACP config option %s=%s: %s",
                        opt_id,
                        target_value,
                        err,
                    )

    async def async_get_or_create_conversation_session(
        self,
        conversation_id: str,
        *,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
        system_prompt_append: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[ACPSessionRecord, bool]:
        """Get an existing ACP session for a HA conversation or create a fresh one."""
        await self.async_ensure_started()

        async with self._session_lock:
            prompt_hash = _hash_text(system_prompt_append)
            has_bridge = bool(mcp_servers)
            existing = self._conversation_sessions.get(conversation_id)
            if (
                existing is not None
                and self.is_running
                and existing.has_llm_bridge == has_bridge
                and existing.system_prompt_hash == prompt_hash
            ):
                existing.last_used = time.monotonic()
                return existing, False

            if existing is not None:
                self._conversation_sessions.pop(conversation_id, None)
                await self.async_close_session(existing.session_id)

            record = await self.async_create_session(
                cwd=cwd,
                mcp_servers=mcp_servers,
                system_prompt_append=system_prompt_append,
                model=model,
                effort=effort,
            )
            self._conversation_sessions[conversation_id] = record
            await self._async_evict_lru_sessions(keep_key=conversation_id)
            return record, True

    async def _async_evict_lru_sessions(self, *, keep_key: str) -> None:
        """Keep the cached conversation session map bounded."""
        while len(self._conversation_sessions) > MAX_CONVERSATION_SESSIONS:
            candidates = [
                (key, rec)
                for key, rec in self._conversation_sessions.items()
                if key != keep_key and not rec.lock.locked()
            ]
            if not candidates:
                break
            oldest_key, oldest_rec = min(candidates, key=lambda item: item[1].last_used)
            self._conversation_sessions.pop(oldest_key, None)
            self._notify_session_evicted(oldest_key)
            await self.async_close_session(oldest_rec.session_id)

    async def async_close_session(self, session_id: str) -> None:
        """Close an ACP session if supported by the agent (best-effort)."""
        if not self.is_running or not self.supports_close_session:
            return
        with suppress(Exception):
            await self._send_request(
                "session/close",
                {"sessionId": session_id},
                timeout=5.0,
            )

    async def async_prompt_stream(
        self,
        session: ACPSessionRecord,
        prompt_blocks: list[dict[str, Any]],
        *,
        timeout: float = 120.0,
    ) -> AsyncGenerator[ACPChunk, None]:
        """Send a prompt turn and stream ACPChunk updates until completion."""
        async with session.lock:
            session.last_used = time.monotonic()
            queue: asyncio.Queue[ACPChunk | None] = asyncio.Queue()
            self._session_queues[session.session_id] = queue

            prompt_task = asyncio.create_task(
                self._send_request(
                    "session/prompt",
                    {
                        "sessionId": session.session_id,
                        "prompt": prompt_blocks,
                    },
                    timeout=None,
                ),
                name=f"antigravity_prompt_{session.session_id}",
            )
            prompt_task.add_done_callback(lambda _task: queue.put_nowait(None))

            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            cancelled_or_timed_out = False

            try:
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        cancelled_or_timed_out = True
                        raise ACPTimeoutError(
                            f"Antigravity ACP prompt timed out after {timeout}s"
                        )
                    try:
                        chunk = await asyncio.wait_for(queue.get(), timeout=remaining)
                    except TimeoutError as err:
                        cancelled_or_timed_out = True
                        raise ACPTimeoutError(
                            f"Antigravity ACP prompt timed out after {timeout}s"
                        ) from err

                    if chunk is None:
                        break
                    yield chunk

                await prompt_task
            except asyncio.CancelledError:
                cancelled_or_timed_out = True
                raise
            finally:
                self._session_queues.pop(session.session_id, None)
                if cancelled_or_timed_out or not prompt_task.done():
                    if not prompt_task.done():
                        prompt_task.cancel()
                    if self.is_running:
                        async def _send_cancel_notification() -> None:
                            with suppress(Exception):
                                await self._send_notification(
                                    "session/cancel",
                                    {"sessionId": session.session_id},
                                )

                        with suppress(BaseException):
                            await asyncio.shield(_send_cancel_notification())
                    with suppress(BaseException):
                        await prompt_task
