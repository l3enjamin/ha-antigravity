"""Stdio-to-loopback-HTTP MCP proxy shim for ACP sessions."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def _make_error_response(req_id: object, code: int, message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        },
        separators=(",", ":"),
    )


def main() -> int:
    """Forward newline-delimited JSON-RPC stdin messages to the HA MCP bridge."""
    parser = argparse.ArgumentParser(description="HA LLM MCP stdio proxy")
    parser.add_argument("--url", required=True, help="Loopback MCP HTTP endpoint URL")
    args = parser.parse_args()

    token = os.environ.get("AGY_HA_MCP_TOKEN", "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        req_id: object = None
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                req_id = parsed.get("id")
        except json.JSONDecodeError:
            sys.stdout.write(_make_error_response(None, -32700, "Invalid JSON") + "\n")
            sys.stdout.flush()
            continue

        req = urllib.request.Request(
            args.url,
            data=line.encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )

        try:
            with opener.open(req, timeout=60) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
                if body:
                    # Emit compact single-line JSON-RPC payload
                    try:
                        compact = json.dumps(json.loads(body), separators=(",", ":"))
                    except json.JSONDecodeError:
                        compact = body.replace("\n", " ")
                    sys.stdout.write(compact + "\n")
                    sys.stdout.flush()
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace").strip()
            if req_id is not None:
                sys.stdout.write(
                    _make_error_response(
                        req_id, -32000, err_body or f"HTTP {err.code}: {err.reason}"
                    )
                    + "\n"
                )
                sys.stdout.flush()
        except Exception as err:  # noqa: BLE001
            if req_id is not None:
                sys.stdout.write(
                    _make_error_response(req_id, -32000, f"Bridge error: {err}") + "\n"
                )
                sys.stdout.flush()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
