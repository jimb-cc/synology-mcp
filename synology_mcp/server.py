"""Entry point for the Synology MCP server.

Importing :mod:`synology_mcp.tools` registers the selected tools on the shared
FastMCP instance; :func:`main` then serves them over stdio (default) or
streamable HTTP (``MCP_TRANSPORT=http``).
"""

from __future__ import annotations

from . import (
    config,
    tools,  # noqa: F401  (import registers the selected tools)
)
from .app import mcp


def build_http_app():
    """Build the ASGI app for the HTTP transport, with its access checks."""
    from mcp.server.transport_security import TransportSecuritySettings

    from .access import CloudflareAccessMiddleware

    if not config.ALLOWED_HOSTS:
        raise RuntimeError(
            "MCP_ALLOWED_HOSTS is required for the HTTP transport: set it to the "
            "public hostname the server is reached at."
        )
    hosts = [h for host in config.ALLOWED_HOSTS for h in (host, f"{host}:*")]
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"https://{h}" for h in config.ALLOWED_HOSTS],
    )
    # Plain request/response JSON with no server-side sessions: nothing for a
    # proxy to buffer, and a container restart loses no state.
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    app = mcp.streamable_http_app()

    if config.CF_ACCESS_TEAM_DOMAIN and config.CF_ACCESS_AUD:
        return CloudflareAccessMiddleware(
            app,
            team_domain=config.CF_ACCESS_TEAM_DOMAIN,
            audience=config.CF_ACCESS_AUD,
            allowed_emails=config.CF_ACCESS_ALLOWED_EMAILS,
        )
    if config.ALLOW_UNAUTHENTICATED:
        return app
    raise RuntimeError(
        "Refusing to serve HTTP without authentication. Set CF_ACCESS_TEAM_DOMAIN "
        "and CF_ACCESS_AUD to verify Cloudflare Access tokens, or set "
        "MCP_ALLOW_UNAUTHENTICATED=true if another layer already authenticates "
        "every request."
    )


def main() -> None:
    if config.TRANSPORT == "stdio":
        mcp.run()
        return
    if config.TRANSPORT in ("http", "streamable-http"):
        import uvicorn

        uvicorn.run(build_http_app(), host=config.HTTP_HOST, port=config.HTTP_PORT,
                    log_level="info")
        return
    raise RuntimeError(f"Unknown MCP_TRANSPORT {config.TRANSPORT!r}; use 'stdio' or 'http'.")


if __name__ == "__main__":
    main()
