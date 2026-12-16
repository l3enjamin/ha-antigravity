"""Config flow for Antigravity Agent integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
import shlex
from typing import Any, override

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import llm, selector

from .binary_manager import (
    AntigravityRuntime,
    OAuthLoginSession,
    build_mcp_add_args,
    find_system_binary,
    parse_mcp_list,
)
from .const import (
    CONF_API_KEY,
    CONF_APPROVAL_TIMEOUT,
    CONF_BINARY_PATH,
    CONF_CLEAR_API_KEY,
    CONF_DANGEROUSLY_SKIP_PERMISSIONS,
    CONF_EFFORT,
    CONF_ISOLATE_HOME,
    CONF_LLM_HASS_API,
    CONF_MODEL,
    CONF_NOTIFY_TARGETS,
    CONF_OAUTH_CODE,
    CONF_PERMISSION_MODE,
    CONF_PERSISTENT_NOTIFICATIONS,
    CONF_SANDBOX,
    CONF_SIGN_IN_WITH_GOOGLE,
    CONF_SYSTEM_PROMPT,
    CONF_TIMEOUT,
    CONF_WORKING_DIR,
    DEFAULT_APPROVAL_TIMEOUT,
    DEFAULT_EFFORT,
    DEFAULT_ISOLATE_HOME,
    DEFAULT_NAME,
    DEFAULT_PERMISSION_MODE,
    DEFAULT_PERSISTENT_NOTIFICATIONS,
    DEFAULT_TIMEOUT,
    DEFAULT_VOICE_PROMPT,
    DOMAIN,
    EFFORT_OPTIONS,
    PERMISSION_MODE_AUTO_APPROVE,
    PERMISSION_MODES,
)

_LOGGER = logging.getLogger(__name__)
_SAFE_MCP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _discover_notify_options(
    hass: HomeAssistant, saved_targets: list[str]
) -> list[selector.SelectOptionDict]:
    """Discover notify.* services and return dropdown options."""
    notify_services = hass.services.async_services().get("notify", {})
    excluded = {"persistent_notification", "send_message"}
    discovered = sorted(
        (f"notify.{name}" for name in notify_services if name not in excluded),
        key=lambda item: (0 if item.startswith("notify.mobile_app_") else 1, item),
    )
    all_targets = list(dict.fromkeys([*discovered, *saved_targets]))
    return [
        selector.SelectOptionDict(
            value=target, label=target.removeprefix("notify.")
        )
        for target in all_targets
    ]


def _runtime_from_entry(
    hass: HomeAssistant, entry: config_entries.ConfigEntry
) -> AntigravityRuntime:
    """Construct an AntigravityRuntime matching an existing config entry."""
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
    return AntigravityRuntime(
        hass,
        binary_path,
        isolate_home=isolate_home,
        api_key=api_key,
    )


class AntigravityConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Antigravity Agent."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        super().__init__()
        self._oauth_session: OAuthLoginSession | None = None
        self._pending_user_config: dict[str, Any] | None = None

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle initial step."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        errors: dict[str, str] = {}

        if user_input is not None:
            binary_path = user_input.get(CONF_BINARY_PATH) or find_system_binary()
            isolate_home = bool(
                user_input.get(CONF_ISOLATE_HOME, DEFAULT_ISOLATE_HOME)
            )
            api_key = (user_input.get(CONF_API_KEY) or "").strip() or None
            sign_in_with_google = bool(
                user_input.get(CONF_SIGN_IN_WITH_GOOGLE, False)
            )
            runtime = AntigravityRuntime(
                self.hass,
                binary_path,
                isolate_home=isolate_home,
                api_key=api_key,
            )

            try:
                actual_bin = await runtime.async_ensure_binary()
                returncode, _stdout, stderr = await runtime.async_execute(
                    ["--version"], timeout=10.0
                )
                if returncode != 0:
                    raise RuntimeError(
                        f"CLI check returned code {returncode}: {stderr.strip()}"
                    )

                initial_options: dict[str, Any] = {
                    CONF_ISOLATE_HOME: isolate_home,
                    CONF_PERMISSION_MODE: DEFAULT_PERMISSION_MODE,
                    CONF_PERSISTENT_NOTIFICATIONS: DEFAULT_PERSISTENT_NOTIFICATIONS,
                    CONF_APPROVAL_TIMEOUT: DEFAULT_APPROVAL_TIMEOUT,
                }
                if api_key:
                    initial_options[CONF_API_KEY] = api_key
                registered_apis = llm.async_get_apis(self.hass)
                if any(api.id == llm.LLM_API_ASSIST for api in registered_apis):
                    initial_options[CONF_LLM_HASS_API] = [llm.LLM_API_ASSIST]

                if sign_in_with_google and not api_key:
                    self._pending_user_config = {
                        "title": DEFAULT_NAME,
                        "data": {CONF_BINARY_PATH: actual_bin},
                        "options": initial_options,
                    }
                    return await self.async_step_oauth()

                return self.async_create_entry(
                    title=DEFAULT_NAME,
                    data={CONF_BINARY_PATH: actual_bin},
                    options=initial_options,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed to initialize Antigravity CLI")
                errors["base"] = "cannot_connect"

        default_bin = find_system_binary() or "/opt/homebrew/bin/agy"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_BINARY_PATH, default=default_bin): str,
                    vol.Optional(
                        CONF_ISOLATE_HOME, default=DEFAULT_ISOLATE_HOME
                    ): selector.BooleanSelector(),
                    vol.Optional(CONF_API_KEY): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                    vol.Optional(
                        CONF_SIGN_IN_WITH_GOOGLE, default=False
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> FlowResult:
        """Handle re-authentication when Antigravity OAuth credentials expire."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm starting Google OAuth re-authentication."""
        if user_input is not None:
            return await self.async_step_oauth()
        return self.async_show_form(step_id="reauth_confirm")

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Allow signing in with Google OAuth via Reconfigure."""
        return await self.async_step_oauth()

    def _get_oauth_runtime(self) -> AntigravityRuntime:
        """Return an AntigravityRuntime for the active OAuth flow context."""
        if self._pending_user_config is not None:
            opts = self._pending_user_config["options"]
            return AntigravityRuntime(
                self.hass,
                self._pending_user_config["data"].get(CONF_BINARY_PATH),
                isolate_home=bool(opts.get(CONF_ISOLATE_HOME, DEFAULT_ISOLATE_HOME)),
                api_key=opts.get(CONF_API_KEY),
            )
        entry = (
            self._get_reauth_entry()
            if self.source == config_entries.SOURCE_REAUTH
            else self._get_reconfigure_entry()
        )
        return _runtime_from_entry(self.hass, entry)

    async def async_step_oauth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Run interactive `agy acp --login` Google OAuth flow."""
        errors: dict[str, str] = {}
        runtime = self._get_oauth_runtime()

        if user_input is not None and self._oauth_session is not None:
            session = self._oauth_session
            self._oauth_session = None
            try:
                await runtime.async_complete_oauth_login(
                    session, user_input.get(CONF_OAUTH_CODE, "")
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Antigravity OAuth login failed: %s", err)
                errors["base"] = "oauth_login_failed"
            else:
                if self._pending_user_config is not None:
                    pending = self._pending_user_config
                    self._pending_user_config = None
                    return self.async_create_entry(
                        title=pending["title"],
                        data=pending["data"],
                        options=pending["options"],
                    )
                entry = (
                    self._get_reauth_entry()
                    if self.source == config_entries.SOURCE_REAUTH
                    else self._get_reconfigure_entry()
                )
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                reason = (
                    "reauth_successful"
                    if self.source == config_entries.SOURCE_REAUTH
                    else "reconfigure_successful"
                )
                return self.async_abort(
                    reason=reason, translation_domain="homeassistant"
                )
            finally:
                await runtime.async_cancel_oauth_login(session)

        if self._oauth_session is None:
            try:
                self._oauth_session = await runtime.async_start_oauth_login()
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Failed to start Antigravity OAuth login: %s", err)
                return self.async_abort(reason="oauth_start_failed")

        return self.async_show_form(
            step_id="oauth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_OAUTH_CODE): selector.TextSelector(),
                }
            ),
            description_placeholders={"auth_url": self._oauth_session.auth_url},
            errors=errors,
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> AntigravityOptionsFlowHandler:
        """Get options flow for this entry."""
        return AntigravityOptionsFlowHandler()


class AntigravityOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for Antigravity Agent."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        super().__init__()
        self._oauth_session: OAuthLoginSession | None = None

    @override
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "oauth", "mcp_add", "mcp_remove"],
        )

    async def async_step_mcp_add(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add or update an MCP server in the active Antigravity profile."""
        errors: dict[str, str] = {}
        runtime = _runtime_from_entry(self.hass, self.config_entry)

        if user_input is not None:
            server_name = str(user_input.get("name") or "").strip()
            command = str(user_input.get("command") or "").strip()
            server_type = str(user_input.get("type") or "http").strip().lower()
            raw_args = str(user_input.get("args") or "").strip()
            bearer_token = str(user_input.get("bearer_token") or "").strip()
            raw_headers = str(user_input.get("headers") or "")
            raw_env = str(user_input.get("env") or "")

            if not _SAFE_MCP_NAME_RE.fullmatch(server_name):
                errors["name"] = "invalid_mcp_name"
            if not command or command.startswith("-"):
                errors["command"] = "invalid_mcp_command"

            parsed_args: list[str] = []
            if raw_args and not errors:
                try:
                    parsed_args = shlex.split(raw_args)
                except ValueError:
                    errors["args"] = "invalid_mcp_args"

            if not errors:
                header_list: list[str] = []
                if bearer_token:
                    header_list.append(f"Authorization: Bearer {bearer_token}")
                for line in raw_headers.splitlines():
                    stripped = line.strip()
                    if stripped:
                        header_list.append(stripped)

                env_list = [
                    line.strip() for line in raw_env.splitlines() if line.strip()
                ]

                cmd_args = build_mcp_add_args(
                    server_name,
                    command,
                    server_type=server_type,
                    args=parsed_args,
                    headers=header_list or None,
                    env=env_list or None,
                )
                returncode, stdout, stderr = await runtime.async_execute(
                    cmd_args, timeout=30.0
                )
                if returncode != 0:
                    _LOGGER.warning(
                        "Failed to configure MCP server '%s': %s",
                        server_name,
                        stderr or stdout,
                    )
                    errors["base"] = "mcp_config_failed"
                else:
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(
                            self.config_entry.entry_id
                        )
                    )
                    return self.async_create_entry(
                        title="", data=dict(self.config_entry.options or {})
                    )

        return self.async_show_form(
            step_id="mcp_add",
            data_schema=vol.Schema(
                {
                    vol.Required("name"): selector.TextSelector(),
                    vol.Optional("type", default="http"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["http", "stdio"],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required("command"): selector.TextSelector(),
                    vol.Optional("bearer_token"): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                    vol.Optional("args"): selector.TextSelector(),
                    vol.Optional("headers"): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=True)
                    ),
                    vol.Optional("env"): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=True)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_mcp_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remove a configured MCP server from the active Antigravity profile."""
        errors: dict[str, str] = {}
        runtime = _runtime_from_entry(self.hass, self.config_entry)

        if user_input is not None:
            server_name = str(user_input.get("name") or "").strip()
            returncode, stdout, stderr = await runtime.async_execute(
                ["mcp", "remove", server_name], timeout=15.0
            )
            if returncode != 0:
                _LOGGER.warning(
                    "Failed to remove MCP server '%s': %s",
                    server_name,
                    stderr or stdout,
                )
                errors["base"] = "mcp_config_failed"
            else:
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self.config_entry.entry_id
                    )
                )
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options or {})
                )

        returncode, stdout, _stderr = await runtime.async_execute(
            ["mcp", "list"], timeout=15.0
        )
        servers = parse_mcp_list(stdout) if returncode == 0 else []
        if not servers:
            return self.async_abort(reason="no_mcp_servers")

        options = [
            selector.SelectOptionDict(
                value=srv["name"],
                label=f"{srv['name']} ({srv['type']}: {srv['target']})",
            )
            for srv in servers
        ]

        return self.async_show_form(
            step_id="mcp_remove",
            data_schema=vol.Schema(
                {
                    vol.Required("name"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_oauth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Authenticate the isolated HA profile with Google OAuth."""
        errors: dict[str, str] = {}
        runtime = _runtime_from_entry(self.hass, self.config_entry)

        if user_input is not None and self._oauth_session is not None:
            session = self._oauth_session
            self._oauth_session = None
            try:
                await runtime.async_complete_oauth_login(
                    session, user_input.get(CONF_OAUTH_CODE, "")
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Antigravity OAuth login failed: %s", err)
                errors["base"] = "oauth_login_failed"
            else:
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options or {})
                )
            finally:
                await runtime.async_cancel_oauth_login(session)

        if self._oauth_session is None:
            try:
                self._oauth_session = await runtime.async_start_oauth_login()
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Failed to start Antigravity OAuth login: %s", err)
                return self.async_abort(reason="oauth_start_failed")

        return self.async_show_form(
            step_id="oauth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_OAUTH_CODE): selector.TextSelector(),
                }
            ),
            description_placeholders={"auth_url": self._oauth_session.auth_url},
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage integration options."""
        options = self.config_entry.options or {}

        if user_input is not None:
            cleaned = dict(user_input)
            for str_key in (CONF_MODEL, CONF_WORKING_DIR, CONF_API_KEY):
                if str_key in cleaned and isinstance(cleaned[str_key], str):
                    cleaned[str_key] = cleaned[str_key].strip()
            clear_api_key = bool(cleaned.pop(CONF_CLEAR_API_KEY, False))
            if clear_api_key:
                cleaned.pop(CONF_API_KEY, None)
            elif not cleaned.get(CONF_API_KEY):
                existing_api_key = options.get(CONF_API_KEY)
                if existing_api_key:
                    cleaned[CONF_API_KEY] = existing_api_key
                else:
                    cleaned.pop(CONF_API_KEY, None)
            return self.async_create_entry(title="", data=cleaned)

        default_perm_mode = options.get(CONF_PERMISSION_MODE)
        if default_perm_mode not in PERMISSION_MODES:
            default_perm_mode = (
                PERMISSION_MODE_AUTO_APPROVE
                if options.get(CONF_DANGEROUSLY_SKIP_PERMISSIONS)
                else DEFAULT_PERMISSION_MODE
            )

        saved_targets = [str(t) for t in (options.get(CONF_NOTIFY_TARGETS) or []) if t]
        notify_options = _discover_notify_options(self.hass, saved_targets)

        registered_apis = llm.async_get_apis(self.hass)
        llm_api_options = [
            selector.SelectOptionDict(value=api.id, label=api.name)
            for api in registered_apis
        ]
        default_llm_apis = (
            [llm.LLM_API_ASSIST]
            if any(api.id == llm.LLM_API_ASSIST for api in registered_apis)
            else []
        )
        if CONF_LLM_HASS_API in options and isinstance(
            options[CONF_LLM_HASS_API], list
        ):
            current_llm_apis = [str(x) for x in options[CONF_LLM_HASS_API] if x]
        else:
            current_llm_apis = default_llm_apis

        saved_model = str(options.get(CONF_MODEL) or "").strip()
        acp_models: list[dict[str, str]] = []
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if entry_data and (acp_client := entry_data.get("acp_client")) is not None:
            runtime = entry_data.get("runtime") or _runtime_from_entry(
                self.hass, self.config_entry
            )
            cwd = runtime.get_default_working_dir(options.get(CONF_WORKING_DIR))
            try:
                acp_models = await acp_client.async_get_available_models(cwd=cwd)
            except Exception:  # noqa: BLE001
                acp_models = []

        if acp_models:
            model_options: list[selector.SelectOptionDict] = [
                selector.SelectOptionDict(
                    value=item["value"], label=item.get("name") or item["value"]
                )
                for item in acp_models
            ]
            if saved_model and all(opt["value"] != saved_model for opt in model_options):
                model_options.append(
                    selector.SelectOptionDict(
                        value=saved_model, label=f"{saved_model} (Unavailable)"
                    )
                )
            model_selector: Any = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=model_options,
                    custom_value=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        else:
            model_selector = selector.TextSelector()

        schema_fields: dict[Any, Any] = {
            vol.Optional(
                CONF_PERMISSION_MODE,
                default=default_perm_mode,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=PERMISSION_MODES,
                    translation_key="permission_mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_NOTIFY_TARGETS,
                default=saved_targets,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=notify_options,
                    multiple=True,
                    custom_value=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_APPROVAL_TIMEOUT,
                default=options.get(
                    CONF_APPROVAL_TIMEOUT, DEFAULT_APPROVAL_TIMEOUT
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=15,
                    max=600,
                    step=5,
                    unit_of_measurement="seconds",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_PERSISTENT_NOTIFICATIONS,
                default=options.get(
                    CONF_PERSISTENT_NOTIFICATIONS,
                    DEFAULT_PERSISTENT_NOTIFICATIONS,
                ),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_LLM_HASS_API,
                default=current_llm_apis,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=llm_api_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_SYSTEM_PROMPT,
                description={
                    "suggested_value": options.get(
                        CONF_SYSTEM_PROMPT, DEFAULT_VOICE_PROMPT
                    )
                },
            ): selector.TemplateSelector(),
            vol.Optional(
                CONF_MODEL,
                description={"suggested_value": saved_model},
            ): model_selector,
            vol.Optional(
                CONF_EFFORT,
                default=options.get(CONF_EFFORT, DEFAULT_EFFORT),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=EFFORT_OPTIONS,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_TIMEOUT,
                default=options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=10,
                    max=600,
                    step=5,
                    unit_of_measurement="seconds",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_SANDBOX,
                default=options.get(CONF_SANDBOX, False),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_ISOLATE_HOME,
                default=options.get(
                    CONF_ISOLATE_HOME, DEFAULT_ISOLATE_HOME
                ),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_WORKING_DIR,
                description={
                    "suggested_value": options.get(CONF_WORKING_DIR, "")
                },
            ): selector.TextSelector(),
            vol.Optional(CONF_API_KEY): selector.TextSelector(
                selector.TextSelectorConfig(
                    type=selector.TextSelectorType.PASSWORD
                )
            ),
        }
        if options.get(CONF_API_KEY):
            schema_fields[vol.Optional(CONF_CLEAR_API_KEY, default=False)] = (
                selector.BooleanSelector()
            )

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(schema_fields),
        )
