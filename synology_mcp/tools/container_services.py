"""Deploy and manage compose-based services on the NAS through the Docker socket.

Unlike the DSM modules this one holds no DSM credentials. It needs:

* the Docker CLI with the compose plugin on ``PATH`` and access to the daemon
  (normally ``/var/run/docker.sock`` mounted into the container), and
* ``MCP_SERVICES_ROOT`` mounted at the same path inside the container as on the
  host.

Each service is one compose project in ``<root>/<name>/``. Every definition is
checked by :mod:`synology_mcp.compose_policy` before anything is written or
started. Secrets live in ``<root>/<name>/.env``, which is created by the NAS
owner; these tools can list the variable *names* in it and can neither read nor
write the file.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from mcp.types import ToolAnnotations

from .. import compose_policy as policy_mod
from .. import config
from ..app import fmt, mcp

COMPOSE_FILE = "compose.yaml"
DEPLOY_LOG = ".deploy.log"
_RESERVED_FILES = {COMPOSE_FILE, "compose.yml", "docker-compose.yaml", "docker-compose.yml",
                   "compose.override.yaml", "compose.override.yml",
                   "docker-compose.override.yaml", "docker-compose.override.yml", DEPLOY_LOG}
MAX_FILES = 200
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 20_000

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


class ServiceError(RuntimeError):
    """A problem to report to the caller as a plain message."""


# ── subprocess plumbing (replaced in tests) ────────────────────────────────────
async def _run(cmd: list[str], cwd: str | None = None, timeout: float = 60) -> tuple[int, str]:
    """Run a command without a shell and return ``(exit_code, combined_output)``."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"timed out after {timeout:.0f}s"
    return proc.returncode or 0, out.decode(errors="replace")


async def _spawn_logged(cmd: list[str], cwd: str, log_path: str) -> asyncio.subprocess.Process:
    """Start a long-running command with its output appended to ``log_path``."""
    with open(log_path, "ab") as log:
        return await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log,
        )


# ── paths and policy ───────────────────────────────────────────────────────────
def _root() -> Path:
    return Path(config.SERVICES_ROOT)


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not policy_mod.SERVICE_NAME_RE.match(name):
        raise ServiceError(
            "Invalid service name: use 1-31 characters of a-z, 0-9 and '-', "
            "starting with a letter or digit."
        )
    if name in config.SERVICES_RESERVED:
        raise ServiceError(f"'{name}' is reserved and cannot be managed with these tools.")
    return name


def _service_dir(name: str, must_exist: bool = True) -> Path:
    path = _root() / _check_name(name)
    if path.is_symlink():
        raise ServiceError(f"{path} is a symlink; refusing to use it.")
    if must_exist and not (path / COMPOSE_FILE).is_file():
        raise ServiceError(f"No service named '{name}'. Use list_managed_services to see them.")
    return path


def _policy(service_dir: Path) -> policy_mod.Policy:
    return policy_mod.Policy(
        service_dir=str(service_dir),
        port_range=policy_mod.parse_port_range(config.SERVICES_PORT_RANGE),
        extra_mounts=policy_mod.parse_extra_mounts(config.SERVICES_EXTRA_MOUNTS),
        host_network=service_dir.name in _host_network_names(),
    )


def _host_network_names() -> frozenset[str]:
    return policy_mod.parse_host_network(config.SERVICES_HOST_NETWORK)


def _allowed_roots(pol: policy_mod.Policy) -> list[str]:
    return [pol.service_dir] + [m.path for m in pol.extra_mounts]


def _symlink_errors(pol: policy_mod.Policy, bind_sources: list[str]) -> list[str]:
    """Reject bind sources that reach outside the allowed roots through a symlink.

    A container can create a symlink inside its own data directory. Without this
    check a later deploy could bind-mount *through* that link to anywhere on the
    host. Paths are compared after resolving links as seen from this process,
    which works because the services root is mounted at its host path.
    """
    errors = []
    roots = [os.path.realpath(r) for r in _allowed_roots(pol)]
    for source in bind_sources:
        real = os.path.realpath(source)
        if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots):
            errors.append(f"bind source {source} resolves to {real}, outside the allowed directories")
    return errors


def _safe_target(base: Path, rel: str) -> Path:
    """Resolve ``rel`` under ``base`` for writing, refusing symlinks and escapes."""
    problem = policy_mod.relative_path_error(rel)
    if problem:
        raise ServiceError(f"file path {rel!r} {problem}")
    parts = Path(os.path.normpath(rel)).parts
    if not parts or parts == (".",):
        raise ServiceError(f"file path {rel!r} is not a file")
    if parts[-1] in _RESERVED_FILES or parts[-1].startswith(".env"):
        raise ServiceError(
            f"file path {rel!r} is reserved (compose files are generated; "
            ".env files are managed by the NAS owner)"
        )
    current = base
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ServiceError(f"file path {rel!r} passes through a symlink")
    return current


def _validate(name: str, compose: dict, files: dict[str, str] | None,
              service_dir: Path) -> policy_mod.Result:
    pol = _policy(service_dir)
    result = policy_mod.check_compose(compose, pol)
    if result.ok:
        result.errors.extend(_symlink_errors(pol, result.bind_sources))
    files = files or {}
    if len(files) > MAX_FILES:
        result.errors.append(f"too many files ({len(files)} > {MAX_FILES})")
    total = 0
    for rel, content in files.items():
        if not isinstance(content, str):
            result.errors.append(f"file {rel!r}: content must be text")
            continue
        total += len(content.encode())
        try:
            _safe_target(service_dir, rel)
        except ServiceError as exc:
            result.errors.append(str(exc))
    if total > MAX_TOTAL_BYTES:
        result.errors.append(f"files total {total} bytes, over the {MAX_TOTAL_BYTES} byte limit")
    return result


def _compose_cmd(name: str, service_dir: Path, *args: str) -> list[str]:
    return ["docker", "compose", "-p", name, "-f", str(service_dir / COMPOSE_FILE),
            "--project-directory", str(service_dir), *args]


def _clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else "…(truncated)…\n" + text[-limit:]


def _tail(path: Path, lines: int = 40) -> str:
    try:
        data = path.read_bytes()[-64_000:].decode(errors="replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-lines:])


def _json_lines(text: str) -> list:
    """Parse docker's ``--format json`` output (one JSON array or JSON lines)."""
    text = text.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        items = []
        for line in text.splitlines():
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return items


async def _ps(name: str, service_dir: Path) -> list[dict]:
    code, out = await _run(_compose_cmd(name, service_dir, "ps", "--all", "--format", "json"))
    if code != 0:
        raise ServiceError(f"docker compose ps failed: {_clip(out, 2000)}")
    return [
        {
            "container": c.get("Name"),
            "service": c.get("Service"),
            "image": c.get("Image"),
            "state": c.get("State"),
            "status": c.get("Status"),
            "health": c.get("Health") or None,
            "exit_code": c.get("ExitCode"),
            "ports": c.get("Ports") or None,
        }
        for c in _json_lines(out)
    ]


async def _compose_projects() -> dict[str, str]:
    code, out = await _run(["docker", "compose", "ls", "--all", "--format", "json"])
    if code != 0:
        raise ServiceError(f"docker compose ls failed: {_clip(out, 2000)}")
    return {p.get("Name"): p.get("Status") for p in _json_lines(out)}


# ── deploy jobs ────────────────────────────────────────────────────────────────
@dataclass
class _Job:
    started: float
    task: asyncio.Task | None = None
    finished: float | None = None
    exit_code: int | None = None
    steps: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        if self.finished is None:
            return "running"
        return "succeeded" if self.exit_code == 0 else "failed"


_jobs: dict[str, _Job] = {}


async def _run_deploy(name: str, service_dir: Path, job: _Job) -> None:
    log_path = str(service_dir / DEPLOY_LOG)
    cmd = _compose_cmd(name, service_dir, "up", "--detach", "--build", "--remove-orphans")
    try:
        proc = await _spawn_logged(cmd, str(service_dir), log_path)
        job.exit_code = await proc.wait()
    except Exception as exc:  # e.g. docker binary missing
        job.exit_code = 127
        with open(log_path, "a") as log:
            log.write(f"\nfailed to run docker compose: {exc}\n")
    finally:
        job.finished = time.time()


def _job_report(name: str, service_dir: Path) -> dict:
    job = _jobs.get(name)
    if job is None:
        return {"deploy": "no deploy has run since the MCP server started"}
    return {
        "deploy": job.state,
        "exit_code": job.exit_code,
        "seconds": round((job.finished or time.time()) - job.started, 1),
        "log_tail": _tail(service_dir / DEPLOY_LOG),
    }


def _fail(exc: Exception) -> str:
    return fmt({"ok": False, "error": str(exc)})


# ── tools ──────────────────────────────────────────────────────────────────────
@mcp.tool(annotations=_READ)
async def list_managed_services() -> str:
    """List the compose services managed under the services root, with their run state."""
    try:
        root = _root()
        projects = await _compose_projects()
        services = []
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                if entry.is_dir() and not entry.is_symlink() and (entry / COMPOSE_FILE).is_file():
                    services.append({
                        "name": entry.name,
                        "status": projects.get(entry.name, "not created"),
                        "has_env_file": (entry / ".env").is_file(),
                    })
        managed = {s["name"] for s in services}
        return fmt({
            "services_root": str(root),
            "port_range": config.SERVICES_PORT_RANGE,
            "host_network_allowed_for": sorted(_host_network_names()),
            "services": services,
            "other_compose_projects": sorted(p for p in projects if p and p not in managed),
        })
    except (ServiceError, ValueError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def validate_service(name: str, compose: dict, files: dict[str, str] | None = None) -> str:
    """
    Check a service definition against the NAS policy without changing anything.

    Args:
        name: Service name (a-z, 0-9, '-'); becomes the compose project name
        compose: The compose definition as a JSON object (not YAML text)
        files: Optional extra files, as {relative/path: text content}
    """
    try:
        service_dir = _service_dir(name, must_exist=False)
        return fmt(_validate(name, compose, files, service_dir).as_dict())
    except (ServiceError, ValueError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_WRITE)
async def deploy_service(name: str, compose: dict, files: dict[str, str] | None = None,
                         wait_seconds: int = 45) -> str:
    """
    Create or update a service and start it with ``docker compose up -d --build``. [control]

    The definition must pass the policy: bind mounts only under the service's own
    directory (use relative paths such as ./data), host ports inside the allowed
    range, no privileged mode, host networking, added capabilities or devices.
    The one exception: a service the NAS owner has listed in
    MCP_SERVICES_HOST_NETWORK (see list_managed_services) may set
    ``network_mode: host``, without ``ports`` or ``networks``.
    Secrets go in the service's .env file, which the NAS owner creates; reference
    them as ${NAME} under ``environment``.

    Builds can be slow on a NAS. If the deploy is still running after
    ``wait_seconds``, this returns ``"deploy": "running"``; poll
    get_deploy_status until it finishes.

    Args:
        name: Service name (a-z, 0-9, '-'); becomes the compose project name
        compose: The compose definition as a JSON object (not YAML text)
        files: Optional extra files (Dockerfile, source code), as
            {relative/path: text content}. Existing files not listed are kept.
        wait_seconds: How long to wait for the deploy before returning (0-300)
    """
    try:
        service_dir = _service_dir(name, must_exist=False)
        running = _jobs.get(name)
        if running and running.finished is None:
            raise ServiceError(f"A deploy of '{name}' is already running; use get_deploy_status.")
        result = _validate(name, compose, files, service_dir)
        if not result.ok:
            return fmt({"deployed": False, **result.as_dict()})
        if not (service_dir / COMPOSE_FILE).is_file() and name in await _compose_projects():
            raise ServiceError(
                f"A compose project named '{name}' already exists but is not managed here."
            )

        service_dir.mkdir(parents=True, exist_ok=True)
        for rel, content in (files or {}).items():
            target = _safe_target(service_dir, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        # JSON is valid YAML, so compose reads exactly the object that was checked.
        (service_dir / COMPOSE_FILE).write_text(json.dumps(compose, indent=2) + "\n")
        (service_dir / DEPLOY_LOG).write_text("")

        job = _Job(started=time.time())
        _jobs[name] = job
        job.task = asyncio.create_task(_run_deploy(name, service_dir, job))
        wait = max(0, min(int(wait_seconds), 300))
        if wait:
            await asyncio.wait({job.task}, timeout=wait)

        report = {"deployed": job.state == "succeeded", **_job_report(name, service_dir),
                  "warnings": result.warnings,
                  "published_ports": sorted(set(result.published_ports)),
                  "host_network_services": sorted(result.host_network_services)}
        if job.finished is not None:
            report["containers"] = await _ps(name, service_dir)
        return fmt(report)
    except (ServiceError, ValueError, OSError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def get_deploy_status(name: str) -> str:
    """
    Report the latest deploy of a service: state, log tail and containers.

    Args:
        name: Service name (from list_managed_services)
    """
    try:
        service_dir = _service_dir(name)
        report = _job_report(name, service_dir)
        report["containers"] = await _ps(name, service_dir)
        return fmt(report)
    except ServiceError as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def get_service_status(name: str) -> str:
    """
    Show a service's containers, their state, health and published ports.

    Args:
        name: Service name (from list_managed_services)
    """
    try:
        service_dir = _service_dir(name)
        return fmt({"name": name, "containers": await _ps(name, service_dir)})
    except ServiceError as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def get_service_logs(name: str, lines: int = 100, service: str | None = None) -> str:
    """
    Get recent container logs for a service.

    Args:
        name: Service name (from list_managed_services)
        lines: Number of recent lines per container (1-1000, default 100)
        service: Optional compose service within the project to limit to
    """
    try:
        service_dir = _service_dir(name)
        args = ["logs", "--no-color", "--timestamps", "--tail", str(max(1, min(int(lines), 1000)))]
        if service:
            if not policy_mod._COMPOSE_KEY_RE.match(service):
                raise ServiceError("Invalid compose service name.")
            args.append(service)
        code, out = await _run(_compose_cmd(name, service_dir, *args))
        return fmt({"name": name, "ok": code == 0, "logs": _clip(out)})
    except ServiceError as exc:
        return _fail(exc)


@mcp.tool(annotations=_WRITE)
async def control_service(name: str, action: str) -> str:
    """
    Start, stop or restart a service's containers. [control]

    Args:
        name: Service name (from list_managed_services)
        action: "start", "stop" or "restart"
    """
    try:
        if action not in ("start", "stop", "restart"):
            raise ServiceError('action must be "start", "stop" or "restart"')
        service_dir = _service_dir(name)
        code, out = await _run(_compose_cmd(name, service_dir, action), timeout=120)
        return fmt({"name": name, "action": action, "ok": code == 0,
                    "output": _clip(out, 4000), "containers": await _ps(name, service_dir)})
    except ServiceError as exc:
        return _fail(exc)


@mcp.tool(annotations=_DESTRUCTIVE)
async def remove_service(name: str, delete_files: bool = False) -> str:
    """
    Stop a service and remove its containers and networks. [control]

    With ``delete_files`` the service directory is deleted too, including its
    data, named volumes and .env file. That cannot be undone.

    Args:
        name: Service name (from list_managed_services)
        delete_files: Also delete the service's directory, volumes and .env
    """
    try:
        service_dir = _service_dir(name)
        job = _jobs.get(name)
        if job and job.finished is None:
            raise ServiceError(f"A deploy of '{name}' is still running; wait for it to finish.")
        args = ["down", "--remove-orphans"] + (["--volumes"] if delete_files else [])
        code, out = await _run(_compose_cmd(name, service_dir, *args), timeout=180)
        if code != 0:
            return fmt({"name": name, "removed": False, "output": _clip(out, 4000)})
        if delete_files:
            shutil.rmtree(service_dir)
            _jobs.pop(name, None)
        return fmt({"name": name, "removed": True, "files_deleted": delete_files,
                    "output": _clip(out, 4000)})
    except (ServiceError, OSError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def list_service_files(name: str) -> str:
    """
    List the files in a service's directory (three levels deep, .env values never shown).

    Args:
        name: Service name (from list_managed_services)
    """
    try:
        service_dir = _service_dir(name)
        entries = []
        for dirpath, dirnames, filenames in os.walk(service_dir, followlinks=False):
            rel_dir = Path(dirpath).relative_to(service_dir)
            if len(rel_dir.parts) >= 3:
                dirnames[:] = []
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                entries.append({"path": str(rel_dir / filename),
                                "bytes": full.lstat().st_size,
                                "symlink": full.is_symlink() or None})
                if len(entries) >= 500:
                    return fmt({"name": name, "truncated": True, "files": entries})
        return fmt({"name": name, "files": entries})
    except (ServiceError, OSError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def read_service_file(name: str, path: str, max_bytes: int = 20000) -> str:
    """
    Read a text file from a service's directory. .env files cannot be read.

    Args:
        name: Service name (from list_managed_services)
        path: Path relative to the service directory
        max_bytes: Maximum number of bytes to return (default 20000)
    """
    try:
        service_dir = _service_dir(name)
        problem = policy_mod.relative_path_error(path)
        if problem:
            raise ServiceError(f"path {problem}")
        if Path(path).name.startswith(".env"):
            raise ServiceError(".env files hold secrets and cannot be read; "
                               "use get_service_env_keys for the variable names.")
        real_root = os.path.realpath(service_dir)
        real = os.path.realpath(service_dir / path)
        if not real.startswith(real_root.rstrip("/") + "/"):
            raise ServiceError("path resolves outside the service directory")
        if Path(real).name.startswith(".env"):
            raise ServiceError(".env files hold secrets and cannot be read.")
        with open(real, "rb") as handle:
            data = handle.read(max(1, min(int(max_bytes), 200_000)) + 1)
        limit = max(1, min(int(max_bytes), 200_000))
        return fmt({"name": name, "path": path, "truncated": len(data) > limit,
                    "content": data[:limit].decode(errors="replace")})
    except (ServiceError, OSError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def get_service_env_keys(name: str) -> str:
    """
    List the variable names defined in a service's .env file (never the values).

    Args:
        name: Service name (from list_managed_services)
    """
    try:
        service_dir = _service_dir(name)
        env_path = service_dir / ".env"
        if env_path.is_symlink() or not env_path.is_file():
            return fmt({"name": name, "env_file": False, "keys": []})
        keys = []
        for line in env_path.read_text(errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                keys.append(line.split("=", 1)[0].removeprefix("export ").strip())
        return fmt({"name": name, "env_file": True, "keys": keys})
    except (ServiceError, OSError) as exc:
        return _fail(exc)


@mcp.tool(annotations=_READ)
async def get_docker_host_resources() -> str:
    """Report the Docker host's memory, CPU count, container counts and disk used by Docker."""
    try:
        code, info_out = await _run(["docker", "info", "--format", "json"])
        if code != 0:
            raise ServiceError(f"docker info failed: {_clip(info_out, 2000)}")
        info = (_json_lines(info_out) or [{}])[0]
        _, df_out = await _run(["docker", "system", "df", "--format", "json"])
        meminfo = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    meminfo[key] = round(int(value.split()[0]) / 1024)
        except (OSError, ValueError, IndexError):
            pass
        return fmt({
            "docker_version": info.get("ServerVersion"),
            "cpus": info.get("NCPU"),
            "memory_mb": meminfo or {"MemTotal": round((info.get("MemTotal") or 0) / 1048576)},
            "containers": {"running": info.get("ContainersRunning"),
                           "stopped": info.get("ContainersStopped")},
            "images": info.get("Images"),
            "disk_usage": [
                {"type": d.get("Type"), "size": d.get("Size"), "reclaimable": d.get("Reclaimable")}
                for d in _json_lines(df_out)
            ],
        })
    except ServiceError as exc:
        return _fail(exc)


@mcp.tool(annotations=_DESTRUCTIVE)
async def prune_docker_images(all_unused: bool = False) -> str:
    """
    Delete Docker images to free disk space. [control]

    By default only dangling (untagged) images are removed. With ``all_unused``
    every image not used by a container is removed, including ones other
    projects would have to download again.

    Args:
        all_unused: Remove all images without a container, not just dangling ones
    """
    try:
        cmd = ["docker", "image", "prune", "--force"] + (["--all"] if all_unused else [])
        code, out = await _run(cmd, timeout=180)
        return fmt({"ok": code == 0, "output": _clip(out, 4000)})
    except ServiceError as exc:
        return _fail(exc)
