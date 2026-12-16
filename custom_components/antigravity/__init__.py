"""Antigravity Agent integration for Home Assistant."""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .acp_client import AntigravityACPClient
from .approval_manager import ApprovalManager
from .binary_manager import AntigravityRuntime, build_mcp_add_args
from .const import (
    CONF_API_KEY,
    CONF_BINARY_PATH,
    CONF_ISOLATE_HOME,
    CONF_SANDBOX,
    DEFAULT_ISOLATE_HOME,
    DOMAIN,
    PERMISSION_MODE_AUTO_APPROVE,
)
from .llm_mcp_bridge import AntigravityLLMMCPBridge

_LOGGER = logging.getLogger(__name__)

_SAFE_MCP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

PLATFORMS = [Platform.AI_TASK, Platform.CONVERSATION]

DOMAIN_SERVICES = (
    "install_plugin",
    "list_plugins",
    "configure_mcp_server",
    "list_mcp_servers",
    "respond_approval",
    "list_pending_approvals",
    "restart_acp",
)


def _iter_entry_records(
    hass: HomeAssistant, entry_id: str | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """Return active `(entry_id, record)` pairs, optionally filtered by entry_id."""
    entries: dict[str, dict[str, Any]] = hass.data.get(DOMAIN, {})
    if entry_id is not None:
        record = entries.get(entry_id)
        return [(entry_id, record)] if record else []
    return list(entries.items())


def _get_primary_entry(
    hass: HomeAssistant, entry_id: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Return the active `(entry_id, record)` or raise a clear error."""
    records = _iter_entry_records(hass, entry_id=entry_id)
    if not records:
        raise HomeAssistantError("No active Antigravity integration entry is loaded")
    return records[0]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the Antigravity integration."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Antigravity from a config entry."""
    options = entry.options or {}
    binary_path = entry.data.get(CONF_BINARY_PATH)
    isolate_home = bool(
        options.get(
            CONF_ISOLATE_HOME,
            entry.data.get(CONF_ISOLATE_HOME, DEFAULT_ISOLATE_HOME),
        )
    )
    api_key = (
        options.get(CONF_API_KEY) or entry.data.get(CONF_API_KEY) or ""
    ).strip() or None

    runtime = AntigravityRuntime(
        hass,
        binary_path,
        isolate_home=isolate_home,
        api_key=api_key,
    )

    try:
        await runtime.async_ensure_binary()
    except Exception as ex:  # noqa: BLE001
        _LOGGER.warning("Could not pre-verify Antigravity binary: %s", ex)

    approval_manager = ApprovalManager(
        hass, entry.entry_id, lambda: entry.options or {}
    )
    llm_bridge = AntigravityLLMMCPBridge()
    acp_client: AntigravityACPClient | None = None

    async def _async_notify_model_unavailable(
        requested_model: str, fallback_model: str | None
    ) -> None:
        """Create a persistent notification when the configured model is unavailable."""
        fallback_line = (
            f"Falling back to lowest-tier model `{fallback_model}`."
            if fallback_model
            else "Using the ACP server's default model."
        )
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "notification_id": f"antigravity_model_unavailable_{entry.entry_id}",
                "title": "Antigravity Model Unavailable",
                "message": (
                    f"Configured model `{requested_model}` is not available in your "
                    f"Antigravity profile. {fallback_line}\n\n"
                    "[Open Antigravity Settings](/config/integrations/integration/antigravity)"
                ),
            },
            blocking=False,
        )

    try:
        await approval_manager.async_start()
        await llm_bridge.async_start()

        perm_mode = approval_manager.get_effective_permission_mode()
        acp_client = AntigravityACPClient(
            hass,
            runtime,
            approval_manager.async_request_permission,
            sandbox=bool(options.get(CONF_SANDBOX, False)),
            auto_approve=(perm_mode == PERMISSION_MODE_AUTO_APPROVE),
            on_session_evicted=llm_bridge.unbind,
            on_model_unavailable=_async_notify_model_unavailable,
        )

        try:
            await acp_client.async_ensure_started()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.warning(
                "Antigravity ACP server did not pre-start (will start on demand): %s",
                ex,
            )

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "runtime": runtime,
            "approval_manager": approval_manager,
            "llm_bridge": llm_bridge,
            "acp_client": acp_client,
        }

        await _async_register_services(hass)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if not hass.data.get(DOMAIN):
            for service_name in DOMAIN_SERVICES:
                if hass.services.has_service(DOMAIN, service_name):
                    hass.services.async_remove(DOMAIN, service_name)
        if acp_client is not None:
            await acp_client.async_close()
        await llm_bridge.async_stop()
        await approval_manager.async_stop()
        raise

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    entry_data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if entry_data:
        await entry_data["acp_client"].async_close()
        await entry_data["llm_bridge"].async_stop()
        await entry_data["approval_manager"].async_stop()

    if not hass.data.get(DOMAIN):
        for service_name in DOMAIN_SERVICES:
            if hass.services.has_service(DOMAIN, service_name):
                hass.services.async_remove(DOMAIN, service_name)

    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry on options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register Antigravity management and approval services."""

    async def handle_install_plugin(call: ServiceCall) -> None:
        """Install a plugin or skill into the active agy profile and reload."""
        entry_id, record = _get_primary_entry(hass)
        runtime: AntigravityRuntime = record["runtime"]
        plugin_name = call.data["name"].strip()
        if not plugin_name or plugin_name.startswith("-"):
            raise HomeAssistantError(
                "Invalid plugin name: must not be empty or start with '-'"
            )
        returncode, stdout, stderr = await runtime.async_execute(
            ["plugin", "install", plugin_name], timeout=60.0
        )
        if returncode != 0:
            raise HomeAssistantError(
                f"Failed to install plugin '{plugin_name}': {stderr or stdout}"
            )
        await hass.config_entries.async_reload(entry_id)

    async def handle_list_plugins(call: ServiceCall) -> ServiceResponse:
        """List installed plugins/skills in the active agy profile."""
        _, record = _get_primary_entry(hass)
        runtime: AntigravityRuntime = record["runtime"]
        returncode, stdout, stderr = await runtime.async_execute(
            ["plugin", "list"], timeout=15.0
        )
        if returncode != 0:
            raise HomeAssistantError(f"Failed to list plugins: {stderr or stdout}")
        return {"output": stdout.strip()}

    async def handle_configure_mcp(call: ServiceCall) -> None:
        """Add or update an MCP server in the active agy profile and reload."""
        entry_id, record = _get_primary_entry(hass)
        runtime: AntigravityRuntime = record["runtime"]
        server_name = call.data["name"].strip()
        if not _SAFE_MCP_NAME_RE.fullmatch(server_name):
            raise HomeAssistantError(
                f"Invalid MCP server name '{server_name}': must match {_SAFE_MCP_NAME_RE.pattern}"
            )
        command = call.data["command"].strip()
        if not command or command.startswith("-"):
            raise HomeAssistantError(
                "Invalid MCP command/URL: must not be empty or start with '-'"
            )
        server_type = call.data.get("type")
        args = call.data.get("args", [])
        headers = call.data.get("headers")
        env = call.data.get("env")

        cmd_args = build_mcp_add_args(
            server_name,
            command,
            server_type=server_type,
            args=args,
            headers=headers,
            env=env,
        )

        returncode, stdout, stderr = await runtime.async_execute(
            cmd_args, timeout=30.0
        )
        if returncode != 0:
            raise HomeAssistantError(
                f"Failed to configure MCP server '{server_name}': {stderr or stdout}"
            )
        await hass.config_entries.async_reload(entry_id)

    async def handle_list_mcp(call: ServiceCall) -> ServiceResponse:
        """List configured MCP servers in the active agy profile."""
        _, record = _get_primary_entry(hass)
        runtime: AntigravityRuntime = record["runtime"]
        returncode, stdout, stderr = await runtime.async_execute(
            ["mcp", "list"], timeout=15.0
        )
        if returncode != 0:
            raise HomeAssistantError(
                f"Failed to list MCP servers: {stderr or stdout}"
            )
        return {"output": stdout.strip()}

    async def handle_respond_approval(call: ServiceCall) -> None:
        """Resolve a pending ACP tool-approval request."""
        approval_id = call.data["approval_id"]
        option_id = call.data.get("option_id")
        cancel = bool(call.data.get("cancel", False))

        for _, record in _iter_entry_records(hass):
            manager: ApprovalManager = record["approval_manager"]
            if manager.resolve(approval_id, option_id=option_id, cancel=cancel):
                return

        raise HomeAssistantError(
            f"No pending approval '{approval_id}' matched option '{option_id}'"
        )

    async def handle_list_pending_approvals(call: ServiceCall) -> ServiceResponse:
        """Return all active pending ACP tool-approval requests."""
        pending: list[dict[str, Any]] = []
        for _, record in _iter_entry_records(hass):
            manager: ApprovalManager = record["approval_manager"]
            pending.extend(manager.list_pending())
        return {"approvals": pending}

    async def handle_restart_acp(call: ServiceCall) -> None:
        """Restart the persistent ACP subprocess cleanly."""
        entry_id = call.data.get("entry_id")
        records = _iter_entry_records(hass, entry_id=entry_id)
        if not records:
            raise HomeAssistantError("No matching Antigravity entry found to restart")
        for _, record in records:
            acp_client: AntigravityACPClient = record["acp_client"]
            await acp_client.async_close()
            await acp_client.async_ensure_started()

    if not hass.services.has_service(DOMAIN, "install_plugin"):
        hass.services.async_register(
            DOMAIN,
            "install_plugin",
            handle_install_plugin,
            schema=vol.Schema({vol.Required("name"): cv.string}),
        )

    if not hass.services.has_service(DOMAIN, "list_plugins"):
        hass.services.async_register(
            DOMAIN,
            "list_plugins",
            handle_list_plugins,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "configure_mcp_server"):
        hass.services.async_register(
            DOMAIN,
            "configure_mcp_server",
            handle_configure_mcp,
            schema=vol.Schema(
                {
                    vol.Required("name"): cv.string,
                    vol.Required("command"): cv.string,
                    vol.Optional("type"): vol.In(["stdio", "http"]),
                    vol.Optional("args", default=[]): vol.All(
                        cv.ensure_list, [cv.string]
                    ),
                    vol.Optional("headers"): vol.Any(
                        {cv.string: cv.string},
                        vol.All(cv.ensure_list, [cv.string]),
                    ),
                    vol.Optional("env"): vol.Any(
                        {cv.string: cv.string},
                        vol.All(cv.ensure_list, [cv.string]),
                    ),
                }
            ),
        )

    if not hass.services.has_service(DOMAIN, "list_mcp_servers"):
        hass.services.async_register(
            DOMAIN,
            "list_mcp_servers",
            handle_list_mcp,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "respond_approval"):
        hass.services.async_register(
            DOMAIN,
            "respond_approval",
            handle_respond_approval,
            schema=vol.Schema(
                {
                    vol.Required("approval_id"): cv.string,
                    vol.Optional("option_id"): cv.string,
                    vol.Optional("cancel", default=False): cv.boolean,
                }
            ),
        )

    if not hass.services.has_service(DOMAIN, "list_pending_approvals"):
        hass.services.async_register(
            DOMAIN,
            "list_pending_approvals",
            handle_list_pending_approvals,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "restart_acp"):
        hass.services.async_register(
            DOMAIN,
            "restart_acp",
            handle_restart_acp,
            schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
        )
