"""Policy check for compose definitions deployed through the ``services`` tools.

The point of this module is to make "may create containers" mean less than
"may read the whole NAS". A compose definition is accepted only if every
service stays inside its own directory, publishes ports in an agreed range and
asks for no extra privileges.

Design choices:

* **Allow-list, not deny-list.** A service key that is not known to be safe is
  rejected, so a new compose feature is off until someone turns it on here.
* **The definition is a parsed object, never YAML text.** The caller hands over
  a ``dict``, this module inspects it, and the deploy step serialises that same
  object. Docker therefore reads exactly what was checked; there are no anchors,
  merge keys or duplicate keys for two parsers to disagree about.
* **No variable interpolation in sensitive fields.** ``${VAR}`` is resolved by
  compose *after* this check, so it is only allowed where the worst outcome is a
  different string inside the container (``environment``, ``command`` ...).
* **Host networking is a per-service exception the NAS owner grants by name.**
  ``network_mode: host`` is refused unless ``Policy.host_network`` is set, which
  the tools only do for services listed in ``MCP_SERVICES_HOST_NETWORK``. A
  host-networked container shares the NAS's network stack, so the port range
  cannot be enforced on it; the check says so in a warning every time.

This module is pure: it does no I/O and knows nothing about Docker. Checks that
need the filesystem (symlinks under a bind source) live in ``tools/services.py``.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
_COMPOSE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

_TOP_KEYS = {"services", "volumes", "networks", "version"}

# Service keys that cannot widen what a container may reach on the host.
_PLAIN_SERVICE_KEYS = {
    "image", "command", "entrypoint", "environment", "restart", "depends_on",
    "healthcheck", "labels", "working_dir", "user", "mem_limit", "mem_reservation",
    "memswap_limit", "cpus", "cpu_shares", "pids_limit", "stop_grace_period",
    "stop_signal", "init", "tty", "stdin_open", "hostname", "read_only", "tmpfs",
    "extra_hosts", "dns", "platform", "pull_policy", "profiles", "shm_size",
    "cap_drop", "expose", "ulimits",
}
# Service keys that are allowed but have their own validation below.
_CHECKED_SERVICE_KEYS = {
    "build", "volumes", "ports", "env_file", "security_opt", "deploy", "networks",
    "logging",
}
_SERVICE_KEYS = _PLAIN_SERVICE_KEYS | _CHECKED_SERVICE_KEYS

# ``${VAR}`` may appear only under these service keys.
_INTERPOLATION_OK = {"environment", "command", "entrypoint", "healthcheck", "labels"}

_BUILD_KEYS = {"context", "dockerfile", "args", "target", "labels"}
_VOLUME_LONG_KEYS = {"type", "source", "target", "read_only", "bind", "volume", "tmpfs"}
_PORT_LONG_KEYS = {"target", "published", "protocol", "host_ip", "mode", "name"}
_TOP_VOLUME_KEYS = {"labels"}
_TOP_NETWORK_KEYS = {"driver", "internal", "labels", "enable_ipv6"}
_LOG_DRIVERS = {"json-file", "local", "none"}
_NO_NEW_PRIVS = {"no-new-privileges", "no-new-privileges:true"}
# Keys that make no sense, or are refused by Docker, next to ``network_mode: host``.
_HOST_NETWORK_CONFLICTS = ("ports", "networks")


@dataclass(frozen=True)
class ExtraMount:
    """A host path outside the service directory that services may bind-mount."""

    path: str
    read_only: bool = True


@dataclass(frozen=True)
class Policy:
    service_dir: str
    port_range: tuple[int, int] = (8000, 8999)
    extra_mounts: tuple[ExtraMount, ...] = ()
    # True only when the NAS owner has listed this service by name; see
    # ``parse_host_network``. Off means ``network_mode`` is refused outright.
    host_network: bool = False


@dataclass
class Result:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Absolute host paths of every bind source, for the caller's symlink check.
    bind_sources: list[str] = field(default_factory=list)
    published_ports: list[int] = field(default_factory=list)
    # Compose services that asked for (and were allowed) host networking.
    host_network_services: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "published_ports": sorted(set(self.published_ports)),
            "host_network_services": sorted(self.host_network_services),
        }


def parse_extra_mounts(spec: str) -> tuple[ExtraMount, ...]:
    """Parse ``/volume1/media:ro,/volume1/scratch:rw`` (mode defaults to ``ro``)."""
    mounts = []
    for item in (s.strip() for s in spec.split(",")):
        if not item:
            continue
        path, _, mode = item.partition(":")
        mode = (mode or "ro").lower()
        if not path.startswith("/") or mode not in ("ro", "rw"):
            raise ValueError(f"bad extra mount {item!r}; expected /abs/path[:ro|rw]")
        mounts.append(ExtraMount(posixpath.normpath(path), read_only=(mode == "ro")))
    return tuple(mounts)


def parse_port_range(spec: str) -> tuple[int, int]:
    lo, _, hi = spec.partition("-")
    low, high = int(lo), int(hi or lo)
    if not (0 < low <= high < 65536):
        raise ValueError(f"bad port range {spec!r}")
    return low, high


def parse_host_network(spec: str) -> frozenset[str]:
    """Parse ``tapo,other`` into the service names that may use host networking.

    Names must be exact service names; there are no wildcards, so a typo or a
    ``*`` fails loudly instead of quietly widening the exception.
    """
    names = set()
    for item in (s.strip() for s in spec.split(",")):
        if not item:
            continue
        if not SERVICE_NAME_RE.match(item):
            raise ValueError(
                f"bad host-network service name {item!r}; expected exact service names"
            )
        names.add(item)
    return frozenset(names)


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def relative_path_error(rel: object) -> str | None:
    """Return why ``rel`` is not a safe path relative to the service directory."""
    if not isinstance(rel, str) or not rel:
        return "must be a non-empty string"
    if "\x00" in rel or "\\" in rel:
        return "contains an illegal character"
    if rel.startswith(("/", "~")):
        return "must be relative to the service directory"
    if "://" in rel or rel.startswith("git@"):
        return "must be a local path, not a URL"
    norm = posixpath.normpath(rel)
    if norm == ".." or norm.startswith("../"):
        return "escapes the service directory"
    return None


def _find_interpolation(value, path: str, out: list[str]) -> None:
    if isinstance(value, str):
        if "$" in value:
            out.append(path)
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and "$" in k:
                out.append(f"{path}.{k}")
            _find_interpolation(v, f"{path}.{k}", out)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _find_interpolation(v, f"{path}[{i}]", out)


class _Checker:
    def __init__(self, compose: dict, policy: Policy):
        self.compose = compose
        self.policy = policy
        self.root = posixpath.normpath(policy.service_dir)
        self.res = Result()

    def err(self, msg: str) -> None:
        self.res.errors.append(msg)

    # ── top level ────────────────────────────────────────────────────────────
    def run(self) -> Result:
        c = self.compose
        if not isinstance(c, dict):
            self.err("compose must be an object")
            return self.res
        for key in c:
            if not isinstance(key, str) or (key not in _TOP_KEYS and not key.startswith("x-")):
                self.err(f"top-level key {key!r} is not allowed")
        services = c.get("services")
        if not isinstance(services, dict) or not services:
            self.err("compose.services must be a non-empty object")
            return self.res

        volumes = self._top_section("volumes", _TOP_VOLUME_KEYS)
        networks = self._top_section("networks", _TOP_NETWORK_KEYS)
        for name, spec in networks.items():
            if isinstance(spec, dict) and spec.get("driver", "bridge") != "bridge":
                self.err(f"networks.{name}.driver must be 'bridge'")

        for name, svc in services.items():
            where = f"services.{name}"
            if not isinstance(name, str) or not _COMPOSE_KEY_RE.match(name):
                self.err(f"{where}: invalid service name")
                continue
            if not isinstance(svc, dict):
                self.err(f"{where} must be an object")
                continue
            self._service(where, svc, set(volumes), set(networks))
        return self.res

    def _top_section(self, section: str, allowed: set[str]) -> dict:
        raw = self.compose.get(section)
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            self.err(f"{section} must be an object")
            return {}
        for name, spec in raw.items():
            where = f"{section}.{name}"
            if not isinstance(name, str) or not _COMPOSE_KEY_RE.match(name):
                self.err(f"{where}: invalid name")
                continue
            if spec is None:
                continue
            if not isinstance(spec, dict):
                self.err(f"{where} must be an object or null")
                continue
            for key in spec:
                if key not in allowed:
                    self.err(f"{where}.{key} is not allowed (only {sorted(allowed)})")
            hits: list[str] = []
            _find_interpolation(spec, where, hits)
            for hit in hits:
                self.err(f"{hit}: variable interpolation ('$') is not allowed here")
        return raw

    # ── one service ──────────────────────────────────────────────────────────
    def _service(self, where: str, svc: dict, volumes: set[str], networks: set[str]) -> None:
        host_network_ok = self.policy.host_network
        for key, value in svc.items():
            if key not in _SERVICE_KEYS and not (key == "network_mode" and host_network_ok):
                self.err(f"{where}.{key} is not allowed")
                continue
            if key not in _INTERPOLATION_OK:
                hits: list[str] = []
                _find_interpolation(value, f"{where}.{key}", hits)
                for hit in hits:
                    self.err(f"{hit}: variable interpolation ('$') is not allowed here")

        if "image" not in svc and "build" not in svc:
            self.err(f"{where} needs 'image' or 'build'")
        if "image" in svc and not isinstance(svc["image"], str):
            self.err(f"{where}.image must be a string")

        if "build" in svc:
            self._build(f"{where}.build", svc["build"])
        for i, vol in enumerate(_as_list(svc.get("volumes"))):
            self._volume(f"{where}.volumes[{i}]", vol, volumes)
        for i, port in enumerate(_as_list(svc.get("ports"))):
            self._port(f"{where}.ports[{i}]", port)
        for i, entry in enumerate(_as_list(svc.get("env_file"))):
            path = entry.get("path") if isinstance(entry, dict) else entry
            problem = relative_path_error(path)
            if problem:
                self.err(f"{where}.env_file[{i}] {problem}")
        for opt in _as_list(svc.get("security_opt")):
            if opt not in _NO_NEW_PRIVS:
                self.err(f"{where}.security_opt: only 'no-new-privileges:true' is allowed")
        self._deploy(where, svc.get("deploy"))
        self._networks(where, svc.get("networks"), networks)
        if "network_mode" in svc and host_network_ok:
            self._host_network(where, svc)
        logging = svc.get("logging")
        if logging is not None:
            driver = logging.get("driver", "json-file") if isinstance(logging, dict) else None
            if driver not in _LOG_DRIVERS:
                self.err(f"{where}.logging.driver must be one of {sorted(_LOG_DRIVERS)}")

        if "mem_limit" not in svc and not _has_deploy_memory_limit(svc.get("deploy")):
            self.res.warnings.append(f"{where} has no memory limit (set mem_limit)")

    def _build(self, where: str, build) -> None:
        if isinstance(build, str):
            build = {"context": build}
        if not isinstance(build, dict):
            self.err(f"{where} must be a string or object")
            return
        for key in build:
            if key not in _BUILD_KEYS:
                self.err(f"{where}.{key} is not allowed")
        for key in ("context", "dockerfile"):
            if key in build or key == "context":
                problem = relative_path_error(build.get(key, "."))
                if problem:
                    self.err(f"{where}.{key} {problem}")

    def _volume(self, where: str, vol, declared: set[str]) -> None:
        if isinstance(vol, str):
            parts = vol.split(":")
            if len(parts) == 1:
                return  # anonymous volume at a container path
            if len(parts) > 3:
                self.err(f"{where}: cannot parse {vol!r}")
                return
            source, mode = parts[0], (parts[2] if len(parts) == 3 else "")
            read_only = "ro" in mode.split(",")
            is_bind = source.startswith(("/", ".", "~"))
            self._mount(where, "bind" if is_bind else "volume", source, read_only, declared)
            return
        if not isinstance(vol, dict):
            self.err(f"{where} must be a string or object")
            return
        for key in vol:
            if key not in _VOLUME_LONG_KEYS:
                self.err(f"{where}.{key} is not allowed")
        bind_opts = vol.get("bind") or {}
        if not isinstance(bind_opts, dict) or set(bind_opts) - {"create_host_path"}:
            self.err(f"{where}.bind: only 'create_host_path' is allowed")
        kind = vol.get("type")
        if kind == "tmpfs":
            return
        if kind not in ("bind", "volume"):
            self.err(f"{where}.type must be 'bind', 'volume' or 'tmpfs'")
            return
        self._mount(where, kind, vol.get("source"), bool(vol.get("read_only")), declared)

    def _mount(self, where: str, kind: str, source, read_only: bool, declared: set[str]) -> None:
        if kind == "volume":
            if source is None:
                return
            if not isinstance(source, str) or not _COMPOSE_KEY_RE.match(source):
                self.err(f"{where}: invalid volume name {source!r}")
            elif source not in declared:
                self.err(f"{where}: volume {source!r} is not declared under top-level 'volumes'")
            return
        if not isinstance(source, str) or not source or source.startswith("~"):
            self.err(f"{where}: bind source must be a path under the service directory")
            return
        if "\x00" in source or "\\" in source:
            self.err(f"{where}: bind source contains an illegal character")
            return
        absolute = source if source.startswith("/") else posixpath.join(self.root, source)
        absolute = posixpath.normpath(absolute)
        if _within(absolute, self.root):
            self.res.bind_sources.append(absolute)
            return
        for extra in self.policy.extra_mounts:
            if _within(absolute, extra.path):
                if extra.read_only and not read_only:
                    self.err(f"{where}: {extra.path} may only be mounted read-only (add ':ro')")
                else:
                    self.res.bind_sources.append(absolute)
                return
        self.err(
            f"{where}: bind source {source!r} is outside the service directory "
            f"({self.root}) and not an approved extra mount"
        )

    def _port(self, where: str, port) -> None:
        published = None
        if isinstance(port, dict):
            for key in port:
                if key not in _PORT_LONG_KEYS:
                    self.err(f"{where}.{key} is not allowed")
            published = port.get("published")
        elif isinstance(port, (str, int)) and not isinstance(port, bool):
            parts = str(port).split("/")[0].split(":")
            if len(parts) >= 2:
                published = parts[-2]
        else:
            self.err(f"{where} must be a string, number or object")
            return
        if published in (None, ""):
            self.err(
                f"{where}: give an explicit host port in "
                f"{self.policy.port_range[0]}-{self.policy.port_range[1]} "
                "(or use 'expose' for container-to-container traffic)"
            )
            return
        low, _, high = str(published).partition("-")
        try:
            lo, hi = int(low), int(high or low)
        except ValueError:
            self.err(f"{where}: cannot parse host port {published!r}")
            return
        allowed_lo, allowed_hi = self.policy.port_range
        if not (allowed_lo <= lo <= hi <= allowed_hi):
            self.err(f"{where}: host port {published} is outside {allowed_lo}-{allowed_hi}")
            return
        if hi - lo > 100:
            self.err(f"{where}: port range {published} is too wide")
            return
        self.res.published_ports.extend(range(lo, hi + 1))

    def _deploy(self, where: str, deploy) -> None:
        if deploy is None:
            return
        if not isinstance(deploy, dict) or set(deploy) - {"resources"}:
            self.err(f"{where}.deploy: only 'resources' is allowed")
            return
        resources = deploy.get("resources") or {}
        if not isinstance(resources, dict) or set(resources) - {"limits", "reservations"}:
            self.err(f"{where}.deploy.resources: only 'limits' and 'reservations' are allowed")
            return
        for section in ("limits", "reservations"):
            block = resources.get(section) or {}
            if not isinstance(block, dict) or set(block) - {"cpus", "memory", "pids"}:
                self.err(f"{where}.deploy.resources.{section}: only cpus, memory, pids are allowed")

    def _host_network(self, where: str, svc: dict) -> None:
        """``network_mode`` on a service the owner has approved for host networking."""
        if svc["network_mode"] != "host":
            self.err(f"{where}.network_mode: only 'host' is allowed")
            return
        for key in _HOST_NETWORK_CONFLICTS:
            if key in svc:
                self.err(f"{where}.{key} cannot be combined with network_mode: host")
        self.res.host_network_services.append(where.removeprefix("services."))
        self.res.warnings.append(
            f"{where} uses host networking: it shares the NAS's network stack, "
            "can bind any host port and can reach services listening on localhost; "
            "the port range is not enforced for it"
        )

    def _networks(self, where: str, nets, declared: set[str]) -> None:
        if nets is None:
            return
        names = list(nets) if isinstance(nets, (dict, list)) else None
        if names is None:
            self.err(f"{where}.networks must be a list or object")
            return
        for name in names:
            if name != "default" and name not in declared:
                self.err(f"{where}.networks: {name!r} is not declared under top-level 'networks'")
        if isinstance(nets, dict):
            for name, opts in nets.items():
                if opts is not None and (not isinstance(opts, dict) or set(opts) - {"aliases"}):
                    self.err(f"{where}.networks.{name}: only 'aliases' is allowed")


def _has_deploy_memory_limit(deploy) -> bool:
    try:
        return "memory" in deploy["resources"]["limits"]
    except (KeyError, TypeError):
        return False


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def check_compose(compose: dict, policy: Policy) -> Result:
    """Check a parsed compose definition against ``policy``."""
    return _Checker(compose, policy).run()
