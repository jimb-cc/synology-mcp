"""Configuration for the Synology MCP server.

All settings come from environment variables, optionally seeded from a local
``.env`` file. No credentials are ever hard-coded.
"""

from __future__ import annotations

import os
from pathlib import Path


def _load_dotenv() -> None:
    """Seed os.environ from the first ``.env`` found (cwd, then package parent).

    A tiny loader so the project has no hard dependency on python-dotenv.
    Existing real environment variables always win (``setdefault``).
    """
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    for env_path in candidates:
        if not env_path.exists():
            continue
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        break


_load_dotenv()


def _flag(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# ── Connection ───────────────────────────────────────────────────────────────
URL: str = os.getenv("SYNOLOGY_URL", "http://localhost:5000").rstrip("/")
USER: str = os.getenv("SYNOLOGY_USER", "")
PASSWORD: str = os.getenv("SYNOLOGY_PASS", "")

# ── Two-factor auth ────────────────────────────────────────────────────────────
# OTP_CODE is only for the one-time bootstrap; DEVICE_ID is the persistent token
# that lets the server log in without a fresh OTP on every start.
OTP_CODE: str = os.getenv("SYNOLOGY_OTP", "")
DEVICE_ID: str = os.getenv("SYNOLOGY_DEVICE_ID", "")

# ── Behaviour ──────────────────────────────────────────────────────────────────
VERIFY_SSL: bool = _flag("SYNOLOGY_VERIFY_SSL", False)
TIMEOUT: float = float(os.getenv("SYNOLOGY_TIMEOUT", "30"))
SESSION_NAME: str = os.getenv("SYNOLOGY_SESSION_NAME", "SynologyMCP")
DEVICE_NAME: str = os.getenv("SYNOLOGY_DEVICE_NAME", "SynologyMCP")

# Destructive power operations (reboot / shutdown / install DSM update) are
# disabled unless this is explicitly turned on.
ENABLE_POWER_CONTROL: bool = _flag("SYNOLOGY_ENABLE_POWER_CONTROL", False)


# ── Tool selection ─────────────────────────────────────────────────────────────
# Comma-separated tool modules to register (names of files in synology_mcp/tools).
# Empty means every DSM module, which is the upstream behaviour. The Docker-based
# ``services`` module is never loaded unless it is named here.
TOOL_MODULES: tuple[str, ...] = tuple(
    m.strip() for m in os.getenv("MCP_TOOL_MODULES", "").split(",") if m.strip()
)

# ── Transport ──────────────────────────────────────────────────────────────────
# "stdio" (default, for local MCP clients) or "http" (streamable HTTP, for a
# remote connector behind a tunnel).
TRANSPORT: str = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
HTTP_HOST: str = os.getenv("MCP_HOST", "127.0.0.1")
HTTP_PORT: int = int(os.getenv("MCP_PORT", "8080"))
# Public hostname(s) the server is reached at, comma-separated. Requests whose
# Host header is not listed are refused (DNS-rebinding protection).
ALLOWED_HOSTS: tuple[str, ...] = tuple(
    h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()
)

# Cloudflare Access verification for the HTTP transport. With both values set,
# every request must carry a valid Access JWT. Without them the HTTP transport
# refuses to start unless MCP_ALLOW_UNAUTHENTICATED is explicitly true.
CF_ACCESS_TEAM_DOMAIN: str = os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip()
CF_ACCESS_AUD: str = os.getenv("CF_ACCESS_AUD", "").strip()
CF_ACCESS_ALLOWED_EMAILS: frozenset[str] = frozenset(
    e.strip().lower() for e in os.getenv("CF_ACCESS_ALLOWED_EMAILS", "").split(",") if e.strip()
)
ALLOW_UNAUTHENTICATED: bool = _flag("MCP_ALLOW_UNAUTHENTICATED", False)

# ── Container services (tools/services.py) ─────────────────────────────────────
# Each service lives in <SERVICES_ROOT>/<name>. Inside the MCP container this
# directory must be mounted at the SAME path as on the host, because compose
# hands bind-mount paths to the Docker daemon, which resolves them on the host.
SERVICES_ROOT: str = os.getenv("MCP_SERVICES_ROOT", "/volume1/docker/services").rstrip("/")
SERVICES_PORT_RANGE: str = os.getenv("MCP_SERVICES_PORT_RANGE", "8000-8999")
# Host paths outside a service's own directory that services may bind-mount,
# e.g. "/volume1/media:ro,/volume1/scratch:rw". Empty means none.
SERVICES_EXTRA_MOUNTS: str = os.getenv("MCP_SERVICES_EXTRA_MOUNTS", "")
# Exact names of services that may use ``network_mode: host``, e.g. "tapo".
# Empty (the default) means none. A host-networked container shares the NAS's
# network stack, so list a service here only if it truly needs LAN broadcast.
SERVICES_HOST_NETWORK: str = os.getenv("MCP_SERVICES_HOST_NETWORK", "")
# Compose project names the tools must never touch (the MCP stack itself).
SERVICES_RESERVED: frozenset[str] = frozenset(
    n.strip() for n in os.getenv("MCP_SERVICES_RESERVED", "nas-mcp").split(",") if n.strip()
)


def validate() -> None:
    """Raise a helpful error if the minimum required settings are missing."""
    missing = [
        name
        for name, value in (("SYNOLOGY_USER", USER), ("SYNOLOGY_PASS", PASSWORD))
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Missing required environment variable(s): "
            + ", ".join(missing)
            + ". Copy .env.example to .env and fill it in."
        )
