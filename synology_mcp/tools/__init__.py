"""Importing this package registers tools on the shared FastMCP instance.

Each submodule defines ``@mcp.tool()`` functions; importing it runs the
decorators, which attach the tools to ``synology_mcp.app.mcp``.

By default every DSM module is loaded. Set ``MCP_TOOL_MODULES`` to a
comma-separated list to load only those, e.g. ``MCP_TOOL_MODULES=services`` for
a container-only server that holds no DSM credentials.
"""

from __future__ import annotations

import importlib

from .. import config

# Modules that talk to the DSM Web API (need SYNOLOGY_USER / SYNOLOGY_PASS).
DSM_MODULES = (
    "admin",
    "backup",
    "dashboard",
    "docker",
    "downloads",
    "drive",
    "files",
    "hardware",
    "monitoring",
    "network_services",
    "notifications",
    "packages",
    "photos",
    "power",
    "scheduler",
    "security",
    "services",
    "storage",
    "surveillance",
    "system",
    "virtualization",
)
# Modules that drive Docker directly through its socket; opt-in only.
DOCKER_MODULES = ("container_services",)

KNOWN_MODULES = DSM_MODULES + DOCKER_MODULES


def selected_modules() -> tuple[str, ...]:
    chosen = config.TOOL_MODULES or DSM_MODULES
    unknown = [m for m in chosen if m not in KNOWN_MODULES]
    if unknown:
        raise RuntimeError(
            f"Unknown tool module(s) in MCP_TOOL_MODULES: {', '.join(unknown)}. "
            f"Known: {', '.join(KNOWN_MODULES)}"
        )
    return tuple(chosen)


for _name in selected_modules():
    importlib.import_module(f".{_name}", __name__)
