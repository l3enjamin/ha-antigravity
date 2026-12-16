"""Constants for the Antigravity Agent integration."""

from __future__ import annotations

from homeassistant.const import CONF_LLM_HASS_API as HA_CONF_LLM_HASS_API

DOMAIN = "antigravity"

CONF_BINARY_PATH = "binary_path"
CONF_MODEL = "model"
CONF_EFFORT = "effort"
CONF_DANGEROUSLY_SKIP_PERMISSIONS = "dangerously_skip_permissions"
CONF_SANDBOX = "sandbox"
CONF_TIMEOUT = "timeout"

CONF_PERMISSION_MODE = "permission_mode"
PERMISSION_MODE_NOTIFY = "notify"
PERMISSION_MODE_AUTO_APPROVE = "auto_approve"
PERMISSION_MODE_DENY_ALL = "deny_all"
PERMISSION_MODES = [
    PERMISSION_MODE_NOTIFY,
    PERMISSION_MODE_AUTO_APPROVE,
    PERMISSION_MODE_DENY_ALL,
]
DEFAULT_PERMISSION_MODE = PERMISSION_MODE_NOTIFY

CONF_NOTIFY_TARGETS = "notify_targets"
CONF_APPROVAL_TIMEOUT = "approval_timeout"
DEFAULT_APPROVAL_TIMEOUT = 120
CONF_PERSISTENT_NOTIFICATIONS = "persistent_notifications"
DEFAULT_PERSISTENT_NOTIFICATIONS = True

CONF_ISOLATE_HOME = "isolate_home"
DEFAULT_ISOLATE_HOME = True
CONF_WORKING_DIR = "working_dir"
CONF_API_KEY = "api_key"
CONF_CLEAR_API_KEY = "clear_api_key"
CONF_OAUTH_CODE = "oauth_code"
CONF_SIGN_IN_WITH_GOOGLE = "sign_in_with_google"
CONF_LLM_HASS_API = HA_CONF_LLM_HASS_API
CONF_SYSTEM_PROMPT = "system_prompt"

DEFAULT_NAME = "Antigravity Task Agent"
DEFAULT_CONVERSATION_NAME = "Antigravity Assistant"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT = 120

EVENT_APPROVAL_REQUESTED = "antigravity_approval_requested"
ACTION_PREFIX = "AGY_APR"

DEFAULT_VOICE_PROMPT = (
    "You are Antigravity, a helpful voice and smart-home assistant inside Home Assistant. "
    "Respond concisely in plain spoken text suitable for text-to-speech. "
    "Avoid markdown formatting, code fences, bullet symbols, and unnecessary preamble."
)

KNOWN_BINARY_PATHS = [
    "/opt/homebrew/bin/agy",
    "/usr/local/bin/agy",
    "~/.local/bin/agy",
    "~/.gemini/antigravity-cli/bin/agy",
    "/usr/bin/agy",
]

EFFORT_OPTIONS = ["low", "medium", "high"]
