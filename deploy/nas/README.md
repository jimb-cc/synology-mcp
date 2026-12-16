# Running on the NAS as a remote connector

This directory deploys the server on a Synology NAS so a remote MCP client can
create and manage container services there. It loads only the
`container_services` tools, which drive Docker directly and hold **no DSM
credentials**.

```
MCP client ──HTTPS──▶ Cloudflare (Access policy) ──tunnel──▶ cloudflared ──▶ mcp:8080 ──▶ docker.sock
                                                             └──────── compose project "nas-mcp" ────────┘
```

The tunnel is opened outbound by `cloudflared`, so nothing is port-forwarded and
no container port is published on the LAN.

## What the tools can and cannot do

Each service is a compose project in `/volume1/docker/services/<name>/`.
`deploy_service` takes the compose definition as a JSON object plus optional
text files (Dockerfile, source), checks it, writes it and runs
`docker compose up -d --build`.

The check (`synology_mcp/compose_policy.py`) is an allow-list. A definition is
refused if it asks for anything that reaches outside the service's own
directory or raises its privileges:

| Area | Rule |
|---|---|
| Bind mounts | Only paths under the service's own directory (`./data`), plus any folders listed in `MCP_SERVICES_EXTRA_MOUNTS`. Symlinks that lead elsewhere are refused. |
| Ports | Host ports only inside `MCP_SERVICES_PORT_RANGE` (default 8000-8999). |
| Privileges | No `privileged`, `cap_add`, `devices`, host network/pid/ipc, `security_opt` overrides, or the Docker socket. Host networking alone can be granted to named services; see below. |
| Networks and volumes | Only ones the project declares itself; no `external`, no custom drivers. |
| Variables | `${VAR}` only inside `environment`, `command`, `entrypoint`, `healthcheck` and `labels`. |
| Anything else | Service keys not on the allow-list are refused. |

### Host networking for a named service

Some services only work with host networking, typically because they find
devices by LAN broadcast, which cannot leave Docker's bridge network. To allow
it, list the service's exact name in the stack's `.env`:

```
MCP_SERVICES_HOST_NETWORK=tapo
```

then rebuild the project (see Updating). That service, and no other, may now
set `network_mode: host` (without `ports` or `networks`). Every validate and
deploy of it carries a warning, and `list_managed_services` shows the current
list under `host_network_allowed_for`.

Be sparing with this. A host-networked container shares the NAS's network
stack: it can bind any port, so `MCP_SERVICES_PORT_RANGE` is not enforced for
it, and it can reach anything listening on the NAS's localhost. Pin such a
service's image to a version or digest rather than `latest`. The grant is by
exact name, there are no wildcards, and it unlocks nothing else: `privileged`,
`cap_add`, host pid/ipc and the bind-mount rules are unchanged.

Secrets go in `/volume1/docker/services/<name>/.env`, which **you** create. The
tools can list the variable names in it but can neither read nor write the file.

Known limits: containers can still make outbound network connections, and
mounting the Docker socket into the `mcp` container is root-equivalent on the
NAS, so the policy code and the Access policy in front are the real controls.

## One-time setup

1. **Cloudflare tunnel.** Networking > Tunnels > Create Tunnel. Under the tunnel's
   Routes tab add a *Published application*: hostname e.g. `nas.example.com`, service URL
   `http://mcp:8080`. The tunnel token is on the tunnel's Overview page (choose *Docker*).
2. **Cloudflare Access.** Zero Trust > Access controls > Applications > create a
   *Self-hosted* application for the same hostname with a policy that allows only your
   identity. Under *Additional settings* turn on **Managed OAuth** and add your MCP
   client's callback to *Allowed redirect URIs* (for Claude:
   `https://claude.ai/api/mcp/auth_callback`). Note the application's **AUD tag** (same
   page). Your **team domain** is the `issuer` shown at
   `https://nas.example.com/.well-known/oauth-authorization-server`.
3. **NAS folders.** In File Station create `docker/nas-mcp` and
   `docker/services`.
4. **Secrets.** Copy `.env.example` to `/volume1/docker/nas-mcp/.env` and fill
   it in.
5. **Start it.** Container Manager > Project > Create, path
   `/volume1/docker/nas-mcp`, upload `compose.yaml`.
6. **Firewall.** If the DSM firewall denies by default, nothing needs opening:
   the stack makes outbound connections only.
7. **Connect.** Add `https://nas.example.com/mcp` as a custom connector in your
   MCP client and sign in through Access.

The image is built by `.github/workflows/nas-image.yml` and pulled from
`ghcr.io/<owner>/synology-mcp:nas`. If the package is private, either make it
public or log the NAS in to ghcr.io first.

## Updating

Container Manager > Project > nas-mcp > Action > Build (pulls the new image and
recreates the containers). Services under `/volume1/docker/services` keep
running; they are separate compose projects.
