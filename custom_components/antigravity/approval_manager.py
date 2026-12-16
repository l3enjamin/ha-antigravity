"""Interactive tool-approval manager using Home Assistant notifications."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import json
import logging
from typing import Any
import uuid

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_PREFIX,
    CONF_APPROVAL_TIMEOUT,
    CONF_DANGEROUSLY_SKIP_PERMISSIONS,
    CONF_NOTIFY_TARGETS,
    CONF_PERMISSION_MODE,
    CONF_PERSISTENT_NOTIFICATIONS,
    DEFAULT_APPROVAL_TIMEOUT,
    DEFAULT_PERMISSION_MODE,
    DEFAULT_PERSISTENT_NOTIFICATIONS,
    EVENT_APPROVAL_REQUESTED,
    PERMISSION_MODE_AUTO_APPROVE,
    PERMISSION_MODE_DENY_ALL,
    PERMISSION_MODE_NOTIFY,
    PERMISSION_MODES,
)

_LOGGER = logging.getLogger(__name__)

MAX_MOBILE_ACTIONS = 3
MAX_PREVIEW_CHARS = 240


@dataclass(slots=True)
class PendingApproval:
    """Represents an in-flight ACP permission request waiting for a user decision."""

    approval_id: str
    session_id: str
    tool_title: str
    tool_kind: str
    raw_input: Any
    options: list[dict[str, Any]]
    future: asyncio.Future[dict[str, Any]]
    notify_targets: list[str]
    persistent_notification: bool
    created_at: str = field(default_factory=lambda: dt_util.utcnow().isoformat())

    @property
    def tag(self) -> str:
        """Return notification tag / ID for this approval."""
        return f"agy_approval_{self.approval_id}"

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this pending approval."""
        return {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "tool_title": self.tool_title,
            "tool_kind": self.tool_kind,
            "raw_input": self.raw_input,
            "options": self.options,
            "created_at": self.created_at,
        }


def _select_mobile_options(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Select up to 3 representative permission options for mobile action buttons."""
    if len(options) <= MAX_MOBILE_ACTIONS:
        return options

    chosen: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for target_kind in ("allow_once", "allow_always", "reject_once"):
        for opt in options:
            opt_id = str(opt.get("optionId") or "")
            if opt.get("kind") == target_kind and opt_id and opt_id not in seen_ids:
                chosen.append(opt)
                seen_ids.add(opt_id)
                break

    for opt in options:
        if len(chosen) >= MAX_MOBILE_ACTIONS:
            break
        opt_id = str(opt.get("optionId") or "")
        if opt_id and opt_id not in seen_ids:
            chosen.append(opt)
            seen_ids.add(opt_id)

    return chosen[:MAX_MOBILE_ACTIONS]


def _pick_auto_option(
    options: list[dict[str, Any]], preferred_kinds: tuple[str, ...], *, allow_any: bool
) -> dict[str, Any]:
    """Select an automatic ACP RequestPermissionOutcome for auto-approve / deny-all."""
    for kind in preferred_kinds:
        for opt in options:
            if opt.get("kind") == kind and opt.get("optionId"):
                return {"outcome": "selected", "optionId": str(opt["optionId"])}
    if allow_any and options and options[0].get("optionId"):
        return {"outcome": "selected", "optionId": str(options[0]["optionId"])}
    return {"outcome": "cancelled"}


def _format_input_preview(raw_input: Any, max_chars: int = MAX_PREVIEW_CHARS) -> str:
    """Render a compact, safe preview of tool input parameters."""
    if raw_input is None or raw_input == {} or raw_input == "":
        return ""
    if isinstance(raw_input, str):
        text = raw_input.strip()
    else:
        try:
            text = json.dumps(raw_input, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(raw_input)
    if len(text) > max_chars:
        return f"{text[: max_chars - 3]}..."
    return text


class ApprovalManager:
    """Bridges ACP session/request_permission calls to Home Assistant notifications."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        get_options: Callable[[], Mapping[str, Any]],
    ) -> None:
        """Initialize the approval manager."""
        self.hass = hass
        self.entry_id = entry_id
        self._get_options = get_options
        self._pending: dict[str, PendingApproval] = {}
        self._unsub_mobile: CALLBACK_TYPE | None = None

    async def async_start(self) -> None:
        """Subscribe to mobile app notification action events."""
        if self._unsub_mobile is None:
            self._unsub_mobile = self.hass.bus.async_listen(
                "mobile_app_notification_action", self._handle_mobile_action
            )

    async def async_stop(self) -> None:
        """Unsubscribe listeners and cancel any outstanding approval requests."""
        if self._unsub_mobile is not None:
            self._unsub_mobile()
            self._unsub_mobile = None

        pending_items = list(self._pending.values())
        self._pending.clear()
        for pending in pending_items:
            if not pending.future.done():
                pending.future.set_result({"outcome": "cancelled"})
        if pending_items:
            await asyncio.gather(
                *(self._async_cleanup_notifications(item) for item in pending_items),
                return_exceptions=True,
            )

    def get_effective_permission_mode(self) -> str:
        """Return configured permission mode with legacy boolean migration."""
        options = self._get_options()
        mode = options.get(CONF_PERMISSION_MODE)
        if mode in PERMISSION_MODES:
            return str(mode)
        if options.get(CONF_DANGEROUSLY_SKIP_PERMISSIONS):
            return PERMISSION_MODE_AUTO_APPROVE
        return DEFAULT_PERMISSION_MODE

    async def async_request_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Handle an ACP session/request_permission request and return its outcome."""
        mode = self.get_effective_permission_mode()
        options_list: list[dict[str, Any]] = [
            opt for opt in (params.get("options") or []) if isinstance(opt, dict)
        ]

        if mode == PERMISSION_MODE_AUTO_APPROVE:
            return _pick_auto_option(
                options_list, ("allow_once", "allow_always"), allow_any=True
            )

        if mode == PERMISSION_MODE_DENY_ALL:
            return _pick_auto_option(
                options_list, ("reject_once", "reject_always"), allow_any=False
            )

        if not options_list:
            _LOGGER.warning("ACP permission request contained no selectable options")
            return {"outcome": "cancelled"}

        session_id = str(params.get("sessionId") or "")
        tool_call = params.get("toolCall") or {}
        tool_title = str(
            tool_call.get("title") or tool_call.get("kind") or "Tool execution"
        )
        tool_kind = str(tool_call.get("kind") or "other")
        raw_input = tool_call.get("rawInput")

        approval_id = uuid.uuid4().hex[:8]
        input_preview = _format_input_preview(raw_input)
        summary_text = (
            f"{tool_title}\n{input_preview}" if input_preview else tool_title
        )

        config_options = self._get_options()
        notify_targets = [
            str(target)
            for target in (config_options.get(CONF_NOTIFY_TARGETS) or [])
            if target
        ]
        use_persistent = bool(
            config_options.get(
                CONF_PERSISTENT_NOTIFICATIONS, DEFAULT_PERSISTENT_NOTIFICATIONS
            )
        )
        timeout = float(
            config_options.get(CONF_APPROVAL_TIMEOUT, DEFAULT_APPROVAL_TIMEOUT)
        )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        pending = PendingApproval(
            approval_id=approval_id,
            session_id=session_id,
            tool_title=tool_title,
            tool_kind=tool_kind,
            raw_input=raw_input,
            options=options_list,
            future=future,
            notify_targets=notify_targets,
            persistent_notification=use_persistent,
        )
        self._pending[approval_id] = pending

        try:
            await self._async_dispatch_notifications(
                pending, summary_text, input_preview
            )
            self.hass.bus.async_fire(
                EVENT_APPROVAL_REQUESTED,
                {
                    "approval_id": approval_id,
                    "entry_id": self.entry_id,
                    "session_id": session_id,
                    "tool_title": tool_title,
                    "tool_kind": tool_kind,
                    "input_preview": input_preview,
                    "options": options_list,
                },
            )

            try:
                return await asyncio.wait_for(future, timeout=timeout)
            except TimeoutError:
                _LOGGER.warning(
                    "Antigravity approval %s timed out after %ss; denying fail-closed",
                    approval_id,
                    timeout,
                )
                return {"outcome": "cancelled"}
        finally:
            self._pending.pop(approval_id, None)
            try:
                await asyncio.shield(self._async_cleanup_notifications(pending))
            except asyncio.CancelledError:
                pass
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed cleaning up notifications for %s: %s", approval_id, err
                )

    async def _async_dispatch_notifications(
        self,
        pending: PendingApproval,
        summary_text: str,
        input_preview: str,
    ) -> None:
        """Push actionable notifications to configured mobile targets and HA UI."""
        mobile_actions = [
            {
                "action": f"{ACTION_PREFIX}:{pending.approval_id}:{opt['optionId']}",
                "title": str(opt.get("name") or opt["optionId"]),
                **(
                    {"destructive": True}
                    if str(opt.get("kind", "")).startswith("reject")
                    else {}
                ),
            }
            for opt in _select_mobile_options(pending.options)
            if opt.get("optionId")
        ]

        for target in pending.notify_targets:
            service_name = target.removeprefix("notify.")
            if not service_name:
                continue
            try:
                await self.hass.services.async_call(
                    "notify",
                    service_name,
                    {
                        "title": "Antigravity Approval Required",
                        "message": summary_text,
                        "data": {
                            "tag": pending.tag,
                            "group": "antigravity_approvals",
                            "push": {"interruption-level": "time-sensitive"},
                            "importance": "high",
                            "actions": mobile_actions,
                        },
                    },
                    blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Failed to send approval notification to notify.%s: %s",
                    service_name,
                    err,
                )

        if pending.persistent_notification:
            option_lines = "\n".join(
                f"- `{opt.get('optionId')}` ({opt.get('name', opt.get('kind', ''))})"
                for opt in pending.options
                if opt.get("optionId")
            )
            full_preview = _format_input_preview(pending.raw_input, max_chars=800)
            message_lines = [
                f"**Tool:** {pending.tool_title} (`{pending.tool_kind}`)",
                f"**Approval ID:** `{pending.approval_id}`",
            ]
            if full_preview:
                message_lines.append(f"**Input:**\n```\n{full_preview}\n```")
            elif input_preview:
                message_lines.append(f"**Input:** `{input_preview}`")
            if option_lines:
                message_lines.append(f"**Options:**\n{option_lines}")
            message_lines.append(
                "Respond via mobile notification or call `antigravity.respond_approval`."
            )

            try:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "notification_id": pending.tag,
                        "title": f"Antigravity Approval ({pending.approval_id})",
                        "message": "\n\n".join(message_lines),
                    },
                    blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to create persistent notification %s: %s",
                    pending.tag,
                    err,
                )

    async def _async_cleanup_notifications(self, pending: PendingApproval) -> None:
        """Clear mobile push and persistent notifications after an approval resolves."""
        for target in pending.notify_targets:
            service_name = target.removeprefix("notify.")
            if not service_name:
                continue
            try:
                await self.hass.services.async_call(
                    "notify",
                    service_name,
                    {
                        "message": "clear_notification",
                        "data": {"tag": pending.tag},
                    },
                    blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to clear notification %s on notify.%s: %s",
                    pending.tag,
                    service_name,
                    err,
                )

        if pending.persistent_notification:
            try:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": pending.tag},
                    blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to dismiss persistent notification %s: %s",
                    pending.tag,
                    err,
                )

    @callback
    def _handle_mobile_action(self, event: Event) -> None:
        """Handle actionable notification responses from HA Companion App."""
        action = str(event.data.get("action") or "")
        prefix = f"{ACTION_PREFIX}:"
        if not action.startswith(prefix):
            return
        parts = action.split(":", 2)
        if len(parts) != 3:
            return
        _, approval_id, option_id = parts
        if not self.resolve(approval_id, option_id=option_id):
            _LOGGER.debug(
                "Ignored stale or unrecognized mobile approval action: %s", action
            )

    @callback
    def resolve(
        self,
        approval_id: str,
        *,
        option_id: str | None = None,
        cancel: bool = False,
    ) -> bool:
        """Resolve an active pending approval request."""
        pending = self._pending.get(approval_id)
        if pending is None or pending.future.done():
            return False

        if cancel or not option_id:
            pending.future.set_result({"outcome": "cancelled"})
            return True

        matched_id: str | None = None
        for opt in pending.options:
            if opt.get("optionId") == option_id:
                matched_id = str(opt["optionId"])
                break
        if matched_id is None:
            for opt in pending.options:
                if opt.get("kind") == option_id and opt.get("optionId"):
                    matched_id = str(opt["optionId"])
                    break

        if matched_id is None:
            return False

        pending.future.set_result({"outcome": "selected", "optionId": matched_id})
        return True

    @callback
    def list_pending(self) -> list[dict[str, Any]]:
        """Return active pending approvals."""
        return [pending.as_dict() for pending in self._pending.values()]
