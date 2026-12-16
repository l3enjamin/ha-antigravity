# Antigravity Agent for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

A Home Assistant custom integration that connects the **Antigravity CLI (`agy`)** to Home Assistant via a persistent **Agent Client Protocol (ACP)** stdio subprocess (`agy acp --stdio`), exposing both an **AI Task** entity (`ai_task`) and a **Conversation / Assist** entity (`conversation`) with interactive tool-permission approvals and a built-in Home Assistant LLM MCP bridge.

## Features

- **AI Task & Conversation Platforms**:
  - `ai_task`: `AntigravityAITaskEntity` (`Antigravity Task Agent`) for structured and unstructured `ai_task.generate_data` automations.
  - `conversation`: `AntigravityConversationEntity` (`Antigravity Assistant`) for Home Assistant Assist / voice pipelines with TTS-friendly default system prompt.
- **Persistent ACP Runtime**: Manages a persistent `agy acp --stdio` subprocess with automatic binary discovery (`/opt/homebrew/bin/agy`, `/usr/local/bin/agy`, `~/.local/bin/agy`, `~/.gemini/antigravity-cli/bin/agy`, `/usr/bin/agy`), optional isolated `HOME`, and sandbox/model/effort configuration.
- **Interactive Tool Approval Manager**: Supports `notify`, `auto_approve`, and `deny_all` permission modes. When `notify` is active, tool permission requests emit `antigravity_approval_requested` events, create persistent notifications, and send actionable mobile/push notifications (`AGY_APR` actions).
- **Home Assistant LLM MCP Bridge**: Exposes Home Assistant's configured `llm_hass_api` tools to `agy` over a local authenticated HTTP-to-stdio MCP proxy (`_mcp_stdio_proxy.py`).
- **Services**:
  - `antigravity.install_plugin` / `antigravity.list_plugins`
  - `antigravity.configure_mcp_server` / `antigravity.list_mcp_servers`
  - `antigravity.respond_approval` / `antigravity.list_pending_approvals`
  - `antigravity.restart_acp`

## Prerequisites

- The `agy` CLI installed on the Home Assistant host (or accessible at a configured `binary_path`).
- Either a **Gemini API Key** or **Google OAuth** sign-in configured during setup.

## Installation (HACS)

1. Open **HACS** in Home Assistant.
2. Go to **Integrations** → **⋮** (top-right menu) → **Custom repositories**.
3. Add `https://github.com/l3enjamin/ha-antigravity` with category **Integration**.
4. Search for **Antigravity Agent** and click **Download**.
5. Restart Home Assistant.

## Configuration

1. Go to **Settings** → **Devices & Services** → **Add Integration**.
2. Search for **Antigravity Agent**.
3. Choose authentication (Google OAuth or optional Gemini API Key), model, reasoning effort (`low`, `medium`, `high`), permission mode, and optional Home Assistant Assist LLM API exposure.
4. Use **Configure** anytime to update options, add MCP servers, or clear/rotate your API key.

## Developer Documentation

See [docs/DEVELOPER.md](docs/DEVELOPER.md) for the ACP client protocol architecture, LLM MCP bridge, approval manager state machine, and local development notes.
