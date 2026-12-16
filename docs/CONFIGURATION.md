# Configuration

All configuration is read from environment variables. For local use they can be placed
in a `.env` file in the project root (auto-loaded), or supplied via the MCP client's
`env` block. Real environment variables always take precedence over `.env`.

## Variables

### Connection

- **`SYNOLOGY_URL`** *(required)* — base URL of the NAS, e.g. `http://192.168.1.100:5000`
  or `https://192.168.1.100:5001`. No trailing slash needed.
- **`SYNOLOGY_USER`** *(required)* — DSM username.
- **`SYNOLOGY_PASS`** *(required)* — DSM password.

### Two-factor authentication

- **`SYNOLOGY_DEVICE_ID`** — a persistent trusted-device token. Obtain it once with
  `python bootstrap_2fa.py <OTP>`; it is written to `.env` for you. With it set, the
  server logs in without an OTP.
- **`SYNOLOGY_OTP`** — a single OTP code. Only useful for the one-time bootstrap; it
  expires within 30 seconds and should not be relied on for normal operation.

### Behaviour

- **`SYNOLOGY_VERIFY_SSL`** *(default `false`)* — verify the TLS certificate. Set to
  `true` only if your NAS presents a valid (non-self-signed) certificate.
- **`SYNOLOGY_TIMEOUT`** *(default `30`)* — HTTP request timeout in seconds.
- **`SYNOLOGY_SESSION_NAME`** *(default `SynologyMCP`)* — session label shown in DSM.
- **`SYNOLOGY_DEVICE_NAME`** *(default `SynologyMCP`)* — device label shown in DSM's
  trusted-device list.

### Power control

- **`SYNOLOGY_ENABLE_POWER_CONTROL`** *(default `false`)* — when `true`, enables the
  destructive tools `reboot_nas`, `shutdown_nas` and `install_dsm_update`. They raise an
  error while disabled.

### Tool selection

- **`MCP_TOOL_MODULES`** — comma-separated tool modules to load (file names in
  `synology_mcp/tools/`). Empty loads every DSM module. `container_services` is only
  loaded when named here; `MCP_TOOL_MODULES=container_services` gives a container-only
  server that needs no DSM credentials.

### HTTP transport

- **`MCP_TRANSPORT`** *(default `stdio`)* — `stdio` or `http` (streamable HTTP).
- **`MCP_HOST`** / **`MCP_PORT`** *(default `127.0.0.1` / `8080`)* — bind address.
- **`MCP_ALLOWED_HOSTS`** *(required for `http`)* — public hostname(s) the server is
  reached at. Requests with any other `Host` header are refused.
- **`CF_ACCESS_TEAM_DOMAIN`**, **`CF_ACCESS_AUD`** — verify the Cloudflare Access token
  on every request. **`CF_ACCESS_ALLOWED_EMAILS`** optionally restricts identities.
- **`MCP_ALLOW_UNAUTHENTICATED`** *(default `false`)* — the HTTP transport refuses to
  start without the Access settings unless this is `true`.

### Container services

- **`MCP_SERVICES_ROOT`** *(default `/volume1/docker/services`)* — one directory per
  service. Must be mounted at the same path inside the container as on the host.
- **`MCP_SERVICES_PORT_RANGE`** *(default `8000-8999`)* — host ports services may publish.
- **`MCP_SERVICES_EXTRA_MOUNTS`** — extra host folders services may bind-mount, e.g.
  `/volume1/media:ro,/volume1/scratch:rw`.
- **`MCP_SERVICES_HOST_NETWORK`** — exact names of services that may use
  `network_mode: host`, e.g. `tapo`. Empty by default. Such a service shares the NAS's
  network stack, so the port range is not enforced for it.
- **`MCP_SERVICES_RESERVED`** *(default `nas-mcp`)* — project names the tools refuse to touch.

See [`deploy/nas/README.md`](../deploy/nas/README.md) for the full NAS setup.

## Required privileges

Some tools need an account in the **administrators** group: storage/disk/pool info,
users/groups, shared-folder create/delete, security and certificate info, services,
hardware and power control. Read-only file and app tools generally work for normal users
with the relevant permissions. If a tool returns error **105**, the account lacks the
required privilege.

## Choosing a dedicated account

For least privilege, create a DSM user specifically for the server and grant only the
applications and shared folders it needs. Avoid using the built-in `admin` account.
