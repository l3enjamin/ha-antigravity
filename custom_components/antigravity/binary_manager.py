"""Binary and environment manager for Antigravity CLI."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DEFAULT_ISOLATE_HOME, KNOWN_BINARY_PATHS

_LOGGER = logging.getLogger(__name__)

GITHUB_RELEASE_TAG_BASE = (
    "https://github.com/google-antigravity/antigravity-cli/releases/download"
)


def _is_executable_file(path: str | Path) -> bool:
    """Return whether path exists, is a regular file, and is executable."""
    return os.path.isfile(path) and os.access(path, os.X_OK)


_OAUTH_URL_RE = re.compile(r"https://[^\s]+")


@dataclass(slots=True)
class OAuthLoginSession:
    """Active `agy acp --login` subprocess awaiting an authorization code/URL."""

    process: asyncio.subprocess.Process
    auth_url: str


def get_platform_asset_name() -> str:
    """Determine the release asset name for the current system architecture."""
    os_name = sys.platform
    machine = platform.machine().lower()

    arch = "amd64"
    if machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif "arm" in machine:
        arch = "armv7"

    if os_name.startswith("linux"):
        os_tag = "linux"
    elif os_name == "darwin":
        os_tag = "darwin"
    elif os_name in ("win32", "cygwin"):
        os_tag = "windows"
    else:
        os_tag = "linux"

    suffix = ".exe" if os_tag == "windows" else ""
    return f"agy-{os_tag}-{arch}{suffix}"


def build_mcp_add_args(
    name: str,
    command: str,
    *,
    server_type: str | None = None,
    args: list[str] | None = None,
    headers: Mapping[str, Any] | list[str] | None = None,
    env: Mapping[str, Any] | list[str] | None = None,
) -> list[str]:
    """Build CLI arguments for `agy mcp add` with all flags before `<name>`."""
    cmd_args: list[str] = ["mcp", "add"]

    resolved_type = (server_type or "").strip().lower()
    if not resolved_type:
        if command.startswith(("http://", "https://")):
            resolved_type = "http"
        else:
            resolved_type = "stdio"
    cmd_args.extend(["--type", resolved_type])

    if isinstance(headers, Mapping):
        for key, value in headers.items():
            cmd_args.extend(["--header", f"{key}: {value}"])
    elif isinstance(headers, list):
        for item in headers:
            if item and str(item).strip():
                cmd_args.extend(["--header", str(item).strip()])

    if isinstance(env, Mapping):
        for key, value in env.items():
            cmd_args.extend(["--env", f"{key}={value}"])
    elif isinstance(env, list):
        for item in env:
            if item and str(item).strip():
                cmd_args.extend(["--env", str(item).strip()])

    cmd_args.extend([name, "--", command] if resolved_type == "stdio" else [name, command])
    if args:
        cmd_args.extend(str(arg) for arg in args if str(arg))
    return cmd_args


def parse_mcp_list(output: str) -> list[dict[str, str]]:
    """Parse `agy mcp list` table output into a list of server dicts."""
    servers: list[dict[str, str]] = []
    in_table = False
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if not in_table:
            if len(parts) >= 2 and parts[0].upper() == "NAME" and parts[1].upper() == "TYPE":
                in_table = True
            continue
        if len(parts) >= 4:
            servers.append(
                {
                    "name": parts[0],
                    "type": parts[1],
                    "status": parts[2],
                    "target": " ".join(parts[3:]),
                }
            )
    return servers


def find_system_binary() -> str | None:
    """Check standard locations for existing agy installation."""
    which_path = shutil.which("agy")
    if which_path and _is_executable_file(which_path):
        return which_path

    for candidate in KNOWN_BINARY_PATHS:
        expanded = os.path.expanduser(candidate)
        if _is_executable_file(expanded):
            return expanded

    return None


class AntigravityRuntime:
    """Manages the Antigravity binary execution and environment."""

    def __init__(
        self,
        hass: HomeAssistant,
        binary_path: str | None = None,
        *,
        isolate_home: bool = DEFAULT_ISOLATE_HOME,
        api_key: str | None = None,
    ) -> None:
        """Initialize the runtime."""
        self.hass = hass
        self._binary_path = (
            os.path.expanduser(binary_path) if binary_path else None
        )
        self.isolate_home = isolate_home
        self._api_key = api_key or None
        self.storage_dir = Path(hass.config.path(".storage/antigravity"))
        self.workspace_dir = self.storage_dir / "workspace"
        self.bin_dir = self.storage_dir / "bin"
        self.downloaded_binary = self.bin_dir / (
            "agy.exe" if sys.platform == "win32" else "agy"
        )

    @property
    def binary_path(self) -> str:
        """Get the active binary path."""
        if self._binary_path and _is_executable_file(self._binary_path):
            return self._binary_path
        if _is_executable_file(self.downloaded_binary):
            return str(self.downloaded_binary)
        system_bin = find_system_binary()
        if system_bin:
            return system_bin
        return "agy"

    def prepare_dirs(self) -> None:
        """Create required runtime directories synchronously."""
        if self.isolate_home:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            (self.storage_dir / ".config").mkdir(parents=True, exist_ok=True)
            (self.storage_dir / ".local" / "share").mkdir(parents=True, exist_ok=True)
            (self.storage_dir / ".cache").mkdir(parents=True, exist_ok=True)
            (self.storage_dir / ".local" / "state").mkdir(parents=True, exist_ok=True)

    async def async_prepare_dirs(self) -> None:
        """Create required runtime directories off the event loop."""
        await self.hass.async_add_executor_job(self.prepare_dirs)

    def get_env(self) -> dict[str, str]:
        """Get execution environment with optional isolated storage HOME."""
        env = dict(os.environ)
        if self.isolate_home:
            env["HOME"] = str(self.storage_dir)
            env["USERPROFILE"] = str(self.storage_dir)
            env["XDG_CONFIG_HOME"] = str(self.storage_dir / ".config")
            env["XDG_DATA_HOME"] = str(self.storage_dir / ".local" / "share")
            env["XDG_CACHE_HOME"] = str(self.storage_dir / ".cache")
            env["XDG_STATE_HOME"] = str(self.storage_dir / ".local" / "state")
        if self._api_key:
            env["GEMINI_API_KEY"] = self._api_key

        current_path = env.get("PATH", "")
        extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", str(self.bin_dir)]
        env["PATH"] = os.pathsep.join(extra_paths) + (
            f"{os.pathsep}{current_path}" if current_path else ""
        )
        return env

    def get_default_working_dir(self, configured_dir: str | None = None) -> str:
        """Return validated working directory for ACP sessions."""
        if configured_dir and configured_dir.strip():
            expanded = os.path.expanduser(configured_dir.strip())
            if os.path.isdir(expanded):
                return expanded
            _LOGGER.warning(
                "Configured working_dir %s does not exist; falling back to default",
                expanded,
            )
        if self.isolate_home:
            return str(self.workspace_dir)
        return str(Path(self.hass.config.config_dir))

    def build_acp_args(
        self,
        *,
        sandbox: bool = False,
        auto_approve: bool = False,
        add_dirs: list[str] | None = None,
    ) -> list[str]:
        """Build CLI arguments for `agy acp --stdio`."""
        args = ["acp", "--stdio"]
        if sandbox:
            args.append("--sandbox")
        if auto_approve:
            args.append("--dangerously-skip-permissions")
        for directory in add_dirs or []:
            if directory:
                args.extend(["--add-dir", directory])
        return args

    async def async_ensure_binary(self) -> str:
        """Ensure an executable binary is present."""
        if self._binary_path and _is_executable_file(self._binary_path):
            return self._binary_path

        system_bin = find_system_binary()
        if system_bin:
            _LOGGER.info("Found system Antigravity CLI at %s", system_bin)
            return system_bin

        if _is_executable_file(self.downloaded_binary):
            return str(self.downloaded_binary)

        raise FileNotFoundError(
            "Antigravity CLI binary 'agy' not found. Install 'agy' or configure binary_path in integration settings."
        )

    async def async_download_binary(
        self, *, version: str, expected_sha256: str
    ) -> None:
        """Download and checksum-verify a pinned Antigravity CLI release binary."""
        clean_version = version.strip()
        if not clean_version or clean_version.lower() == "latest":
            raise ValueError("A pinned release tag version is required (cannot use 'latest')")
        clean_sha256 = expected_sha256.strip().lower()
        if len(clean_sha256) != 64 or any(
            ch not in "0123456789abcdef" for ch in clean_sha256
        ):
            raise ValueError("expected_sha256 must be a 64-character hex SHA-256 digest")

        asset_name = get_platform_asset_name()
        download_url = f"{GITHUB_RELEASE_TAG_BASE}/{clean_version}/{asset_name}"
        _LOGGER.info("Downloading Antigravity binary from %s", download_url)

        session = async_get_clientsession(self.hass)

        async with session.get(download_url) as response:
            if response.status != 200:
                raise RuntimeError(
                    f"Failed to download {asset_name}: HTTP {response.status}"
                )
            content = await response.read()

        digest = hashlib.sha256(content).hexdigest().lower()
        if digest != clean_sha256:
            raise RuntimeError(
                f"Checksum mismatch for {asset_name}: got {digest}, expected {clean_sha256}"
            )

        def _write_binary() -> None:
            self.bin_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.bin_dir, delete=False) as tmp:
                tmp.write(content)
                tmp_path = Path(tmp.name)
            try:
                tmp_path.chmod(0o755)
                os.replace(tmp_path, self.downloaded_binary)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        await self.hass.async_add_executor_job(_write_binary)
        _LOGGER.info(
            "Successfully downloaded Antigravity binary to %s",
            self.downloaded_binary,
        )

    async def async_execute(
        self,
        args: list[str],
        timeout: float = 120.0,
        stdin_data: str | None = None,
    ) -> tuple[int, str, str]:
        """Execute agy command in background and return (returncode, stdout, stderr)."""
        await self.async_prepare_dirs()
        bin_path = self.binary_path
        env = self.get_env()

        _LOGGER.debug(
            "Executing Antigravity command: %s %s", bin_path, " ".join(args)
        )
        process = await asyncio.create_subprocess_exec(
            bin_path,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        input_bytes = stdin_data.encode("utf-8") if stdin_data is not None else None
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(input=input_bytes), timeout=timeout
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise

        return (
            process.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    async def async_start_oauth_login(
        self, timeout: float = 15.0
    ) -> OAuthLoginSession:
        """Start `agy acp --login` and return the interactive session with its OAuth URL."""
        await self.async_prepare_dirs()
        bin_path = self.binary_path
        env = self.get_env()
        env["BROWSER"] = "/bin/echo"

        process = await asyncio.create_subprocess_exec(
            bin_path,
            "acp",
            "--login",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )

        auth_url: str | None = None
        collected_lines: list[str] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        try:
            assert process.stdout is not None
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError(
                        "Timed out waiting for Antigravity OAuth login URL"
                    )
                line_bytes = await asyncio.wait_for(
                    process.stdout.readline(), timeout=remaining
                )
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if line:
                    collected_lines.append(line)
                if auth_url is None:
                    match = _OAUTH_URL_RE.search(line)
                    if match:
                        auth_url = match.group(0)
                if auth_url and (
                    "paste the authorization code" in line.lower()
                    or "press enter" in line.lower()
                ):
                    return OAuthLoginSession(process=process, auth_url=auth_url)

            if auth_url and process.returncode is None:
                return OAuthLoginSession(process=process, auth_url=auth_url)

            output = "\n".join(collected_lines).strip()
            raise RuntimeError(
                output or "Antigravity OAuth login exited before returning a URL"
            )
        except Exception:
            await self.async_cancel_oauth_login(
                OAuthLoginSession(process=process, auth_url=auth_url or "")
            )
            raise

    async def async_complete_oauth_login(
        self,
        session: OAuthLoginSession,
        code_or_url: str,
        timeout: float = 30.0,
    ) -> None:
        """Send the authorization code or callback URL to an active `agy acp --login` process."""
        cleaned = code_or_url.strip()
        if not cleaned:
            raise ValueError("Authorization code or redirect URL cannot be empty")

        process = session.process
        if process.returncode is not None:
            raise RuntimeError(
                f"Antigravity OAuth login process already exited ({process.returncode})"
            )

        try:
            assert process.stdin is not None
            process.stdin.write(f"{cleaned}\n".encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()

            assert process.stdout is not None
            remaining_bytes, _ = await asyncio.wait_for(
                asyncio.gather(process.stdout.read(), process.wait()),
                timeout=timeout,
            )
        except TimeoutError as err:
            await self.async_cancel_oauth_login(session)
            raise TimeoutError(
                "Timed out waiting for Antigravity OAuth login to complete"
            ) from err

        output = remaining_bytes.decode("utf-8", errors="replace").strip()
        if process.returncode != 0:
            raise RuntimeError(
                output or f"Antigravity OAuth login failed (exit {process.returncode})"
            )

    @staticmethod
    async def async_cancel_oauth_login(
        session: OAuthLoginSession | None,
    ) -> None:
        """Terminate an in-progress `agy acp --login` subprocess cleanly."""
        if session is None:
            return
        process = session.process
        if process.stdin is not None and not process.stdin.is_closing():
            with suppress(Exception):
                process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                with suppress(Exception):
                    await process.wait()
