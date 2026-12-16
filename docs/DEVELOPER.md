# Developer Documentation — Antigravity Agent (`antigravity`)

## Architecture Overview

`custom_components/antigravity` bridges Home Assistant's `ai_task` and `conversation` platforms to the `agy` CLI via a persistent JSON-RPC/ACP stdio subprocess (`agy acp --stdio`).

```text
custom_components/antigravity/
├── __init__.py           # Entry setup, service registration, runtime lifecycle
├── _mcp_stdio_proxy.py   # Stdio-to-HTTP MCP proxy (uses AGY_HA_MCP_TOKEN)
├── acp_client.py         # AntigravityACPClient, session management, ACPError hierarchy
├── ai_task.py            # AntigravityAITaskEntity (Platform.AI_TASK)
├── approval_manager.py   # ApprovalManager & PendingApproval (notify/auto_approve/deny_all)
├── binary_manager.py     # AntigravityRuntime, binary discovery, OAuthLoginSession
├── config_flow.py        # AntigravityConfigFlow & AntigravityOptionsFlowHandler
├── const.py              # Domain constants, defaults, known binary paths
├── conversation.py       # AntigravityConversationEntity (Platform.CONVERSATION)
├── icons.json            # Entity & service icons
├── llm_mcp_bridge.py     # AntigravityLLMMCPBridge (local bearer-authenticated HA LLM API)
├── manifest.json         # Integration metadata (dependencies: ai_task, conversation)
├── services.yaml         # Service schemas (plugins, MCP servers, approvals, ACP restart)
├── translations/en.json  # English UI translations
└── brand/                # Integration icons & logos
```

## Core Subsystems

### 1. ACP Client (`acp_client.py`) & Binary Manager (`binary_manager.py`)
- `AntigravityRuntime` locates `agy` (explicit `binary_path` or `KNOWN_BINARY_PATHS`), manages isolated `HOME` directories (`isolate_home`), injects `GEMINI_API_KEY` if configured, and supports interactive Google OAuth (`OAuthLoginSession`).
- `AntigravityACPClient` maintains a persistent `agy acp --stdio` process, tracks `ACPSessionRecord` instances, and streams `ACPChunk` responses.

### 2. Approval Manager (`approval_manager.py`)
- Intercepts ACP tool-permission requests.
- Depending on `permission_mode` (`notify`, `auto_approve`, `deny_all`), either resolves immediately or creates a `PendingApproval` (8-char ID), fires `antigravity_approval_requested`, creates a persistent notification, and awaits user resolution via `antigravity.respond_approval` or notification action (`AGY_APR`).

### 3. Home Assistant LLM MCP Bridge (`llm_mcp_bridge.py` & `_mcp_stdio_proxy.py`)
- When `llm_hass_api` is enabled, `AntigravityLLMMCPBridge` generates a per-session bearer token (`secrets.token_urlsafe(32)`) and exposes HA's `llm.API` tools to `agy` via `_mcp_stdio_proxy.py` (`AGY_HA_MCP_TOKEN`).

### 4. Services (`__init__.py` & `services.yaml`)
- Registers 7 domain services: `install_plugin`, `list_plugins`, `configure_mcp_server`, `list_mcp_servers`, `respond_approval`, `list_pending_approvals`, and `restart_acp`.
- MCP server names are validated against `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`.

## Local Development & Validation

1. Symlink or copy `custom_components/antigravity` into your Home Assistant `<config>/custom_components/antigravity` directory.
2. Validate JSON & Python syntax:
   ```bash
   python3 -m json.tool custom_components/antigravity/manifest.json > /dev/null
   python3 -m compileall custom_components/antigravity
   ```
3. Run `homeassistant.check_config` in Home Assistant and ensure `.github/workflows/validate.yml` (Hassfest + HACS) passes on push.
