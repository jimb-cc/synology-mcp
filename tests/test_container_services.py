"""Tests for the Docker-backed services tools, with docker itself faked."""

import asyncio
import json
import os

import pytest

from synology_mcp import config
from synology_mcp.tools import container_services as cs

GOOD = {"services": {"web": {"image": "nginx:alpine", "mem_limit": "64m",
                             "ports": ["8080:80"], "volumes": ["./data:/data"]}}}


class FakeProc:
    def __init__(self, code=0, delay=0.0):
        self.code, self.delay = code, delay

    async def wait(self):
        await asyncio.sleep(self.delay)
        return self.code


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """Point the tools at a temp services root and record docker invocations."""
    root = tmp_path / "services"
    root.mkdir()
    monkeypatch.setattr(config, "SERVICES_ROOT", str(root))
    monkeypatch.setattr(config, "SERVICES_PORT_RANGE", "8000-8999")
    monkeypatch.setattr(config, "SERVICES_EXTRA_MOUNTS", "")
    monkeypatch.setattr(config, "SERVICES_HOST_NETWORK", "")
    monkeypatch.setattr(config, "SERVICES_RESERVED", frozenset({"nas-mcp"}))
    cs._jobs.clear()
    state = {"calls": [], "spawned": [], "projects": [], "up_code": 0, "up_delay": 0.0}

    async def fake_run(cmd, cwd=None, timeout=60):
        state["calls"].append(cmd)
        if cmd[:3] == ["docker", "compose", "ls"]:
            return 0, json.dumps([{"Name": n, "Status": "running(1)"} for n in state["projects"]])
        if "ps" in cmd:
            return 0, json.dumps({"Name": "demo-web-1", "Service": "web", "State": "running",
                                  "Status": "Up 2 seconds", "Image": "nginx:alpine"})
        if "logs" in cmd:
            return 0, "web-1  | hello\n"
        return 0, "ok"

    async def fake_spawn(cmd, cwd, log_path):
        state["spawned"].append(cmd)
        with open(log_path, "a") as log:
            log.write("Container demo-web-1  Started\n")
        return FakeProc(state["up_code"], state["up_delay"])

    monkeypatch.setattr(cs, "_run", fake_run)
    monkeypatch.setattr(cs, "_spawn_logged", fake_spawn)
    state["root"] = root
    return state


async def call(tool, **kwargs):
    return json.loads(await tool(**kwargs))


async def test_deploy_writes_checked_definition_and_starts_it(docker):
    files = {"Dockerfile": "FROM nginx:alpine\n", "src/app.py": "print('hi')\n"}
    out = await call(cs.deploy_service, name="demo", compose=GOOD, files=files, wait_seconds=5)
    assert out["deployed"] is True and out["deploy"] == "succeeded"
    assert out["published_ports"] == [8080]
    service_dir = docker["root"] / "demo"
    # compose reads exactly the object that passed the policy
    assert json.loads((service_dir / "compose.yaml").read_text()) == GOOD
    assert (service_dir / "src/app.py").read_text() == "print('hi')\n"
    (cmd,) = docker["spawned"]
    assert cmd == ["docker", "compose", "-p", "demo", "-f", str(service_dir / "compose.yaml"),
                   "--project-directory", str(service_dir),
                   "up", "--detach", "--build", "--remove-orphans"]
    assert out["containers"][0]["state"] == "running"


async def test_rejected_definition_touches_nothing(docker):
    bad = {"services": {"web": {"image": "x", "privileged": True,
                                "volumes": ["/var/run/docker.sock:/var/run/docker.sock"]}}}
    out = await call(cs.deploy_service, name="demo", compose=bad)
    assert out["deployed"] is False and len(out["errors"]) == 2
    assert not (docker["root"] / "demo").exists()
    assert docker["spawned"] == []


@pytest.mark.parametrize("name", ["nas-mcp", "Demo", "../x", "a/b", "", "-x", "x" * 40, "a_b"])
async def test_bad_or_reserved_names_are_refused(docker, name):
    out = await call(cs.deploy_service, name=name, compose=GOOD)
    assert out["ok"] is False
    assert docker["spawned"] == [] and list(docker["root"].iterdir()) == []


@pytest.mark.parametrize("path", [
    ".env", ".env.production", "sub/.env", "compose.yaml", "docker-compose.yml",
    "compose.override.yaml", ".deploy.log", "../escape.txt", "/etc/cron.d/x", "a/../../b", "",
])
async def test_reserved_and_escaping_file_paths_are_refused(docker, path):
    out = await call(cs.deploy_service, name="demo", compose=GOOD, files={path: "x"})
    assert out["deployed"] is False and out["errors"]
    assert not (docker["root"] / "demo").exists()


async def test_existing_env_file_is_never_overwritten_or_read(docker):
    service_dir = docker["root"] / "demo"
    service_dir.mkdir()
    (service_dir / ".env").write_text("API_KEY=supersecret\nexport OTHER = 1\n# c\n")
    await call(cs.deploy_service, name="demo", compose=GOOD, files={"a.txt": "x"}, wait_seconds=5)
    assert (service_dir / ".env").read_text().startswith("API_KEY=supersecret")
    keys = await call(cs.get_service_env_keys, name="demo")
    assert keys["keys"] == ["API_KEY", "OTHER"] and "supersecret" not in json.dumps(keys)
    for path in (".env", "./.env", "x/../.env"):
        out = await call(cs.read_service_file, name="demo", path=path)
        assert out["ok"] is False and "supersecret" not in json.dumps(out)
    os.symlink(service_dir / ".env", service_dir / "innocent.txt")
    out = await call(cs.read_service_file, name="demo", path="innocent.txt")
    assert out["ok"] is False and "supersecret" not in json.dumps(out)


async def test_bind_mount_through_a_symlink_is_refused(docker, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    service_dir = docker["root"] / "demo"
    (service_dir / "data").mkdir(parents=True)
    os.symlink(outside, service_dir / "data" / "link")
    compose = {"services": {"web": {"image": "x", "mem_limit": "1m",
                                    "volumes": ["./data/link:/stolen"]}}}
    out = await call(cs.deploy_service, name="demo", compose=compose)
    assert out["deployed"] is False and "outside the allowed" in out["errors"][0]
    assert docker["spawned"] == []


async def test_file_write_through_a_symlink_is_refused(docker, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    service_dir = docker["root"] / "demo"
    service_dir.mkdir()
    os.symlink(outside, service_dir / "src")
    out = await call(cs.deploy_service, name="demo", compose=GOOD, files={"src/x.py": "x"})
    assert out["deployed"] is False
    assert list(outside.iterdir()) == []


async def test_symlinked_service_directory_is_refused(docker, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    os.symlink(outside, docker["root"] / "demo")
    out = await call(cs.deploy_service, name="demo", compose=GOOD)
    assert out["ok"] is False and list(outside.iterdir()) == []


async def test_unmanaged_project_with_same_name_is_not_taken_over(docker):
    docker["projects"] = ["plex"]
    out = await call(cs.deploy_service, name="plex", compose=GOOD)
    assert out["ok"] is False and "not managed" in out["error"]
    assert docker["spawned"] == []


async def test_slow_deploy_returns_running_then_finishes(docker):
    docker["up_delay"] = 0.3
    out = await call(cs.deploy_service, name="demo", compose=GOOD, wait_seconds=0)
    assert out["deployed"] is False and out["deploy"] == "running"
    again = await call(cs.deploy_service, name="demo", compose=GOOD, wait_seconds=0)
    assert "already running" in again["error"]
    removal = await call(cs.remove_service, name="demo")
    assert "still running" in removal["error"]
    await cs._jobs["demo"].task
    status = await call(cs.get_deploy_status, name="demo")
    assert status["deploy"] == "succeeded" and "Started" in status["log_tail"]


async def test_failed_deploy_reports_log(docker):
    docker["up_code"] = 1
    out = await call(cs.deploy_service, name="demo", compose=GOOD, wait_seconds=5)
    assert out["deployed"] is False and out["deploy"] == "failed" and out["exit_code"] == 1


async def test_status_logs_control_and_remove(docker):
    await call(cs.deploy_service, name="demo", compose=GOOD, wait_seconds=5)
    service_dir = docker["root"] / "demo"
    listing = await call(cs.list_managed_services)
    assert [s["name"] for s in listing["services"]] == ["demo"]
    assert (await call(cs.get_service_status, name="demo"))["containers"]
    assert "hello" in (await call(cs.get_service_logs, name="demo", lines=5))["logs"]
    assert (await call(cs.get_service_logs, name="demo", service="we b; rm"))["ok"] is False
    assert (await call(cs.control_service, name="demo", action="restart"))["ok"] is True
    assert (await call(cs.control_service, name="demo", action="exec"))["ok"] is False
    assert (await call(cs.control_service, name="ghost", action="stop"))["ok"] is False

    kept = await call(cs.remove_service, name="demo")
    assert kept["removed"] is True and service_dir.exists()
    assert "--volumes" not in docker["calls"][-1]
    gone = await call(cs.remove_service, name="demo", delete_files=True)
    assert gone["files_deleted"] is True and not service_dir.exists()
    assert "--volumes" in docker["calls"][-1]


async def test_validate_changes_nothing(docker):
    out = await call(cs.validate_service, name="demo", compose=GOOD)
    assert out["ok"] is True
    assert list(docker["root"].iterdir()) == [] and docker["calls"] == []


async def test_file_listing_and_reading(docker):
    await call(cs.deploy_service, name="demo", compose=GOOD,
               files={"src/app.py": "print('hi')\n"}, wait_seconds=5)
    files = await call(cs.list_service_files, name="demo")
    assert {"compose.yaml", "src/app.py"} <= {f["path"] for f in files["files"]}
    out = await call(cs.read_service_file, name="demo", path="src/app.py")
    assert out["content"] == "print('hi')\n" and out["truncated"] is False
    assert (await call(cs.read_service_file, name="demo", path="../demo2/x"))["ok"] is False
    assert (await call(cs.read_service_file, name="demo", path="/etc/passwd"))["ok"] is False


async def test_commands_never_use_a_shell(docker):
    await call(cs.deploy_service, name="demo", compose=GOOD, wait_seconds=5)
    await call(cs.get_service_logs, name="demo")
    for cmd in docker["calls"] + docker["spawned"]:
        assert isinstance(cmd, list) and cmd[0] == "docker"
        assert all(isinstance(part, str) for part in cmd)


# ── host networking is granted per service name by the NAS owner ──────────────
HOST_NET = {"services": {"web": {"image": "nginx:alpine", "mem_limit": "64m",
                                 "network_mode": "host"}}}


async def test_host_networking_is_refused_unless_the_service_is_listed(docker, monkeypatch):
    out = await call(cs.deploy_service, name="demo", compose=HOST_NET)
    assert out["deployed"] is False
    assert out["errors"] == ["services.web.network_mode is not allowed"]
    assert docker["spawned"] == []

    monkeypatch.setattr(config, "SERVICES_HOST_NETWORK", "other")
    out = await call(cs.validate_service, name="demo", compose=HOST_NET)
    assert out["ok"] is False


async def test_host_networking_deploys_for_a_listed_service_only(docker, monkeypatch):
    monkeypatch.setattr(config, "SERVICES_HOST_NETWORK", "demo")
    out = await call(cs.deploy_service, name="demo", compose=HOST_NET, wait_seconds=5)
    assert out["deployed"] is True
    assert out["host_network_services"] == ["web"]
    assert any("host networking" in w for w in out["warnings"])

    # The grant is by exact name: a neighbour, or a name that merely starts the same, gets nothing.
    for name in ("demo2", "demo-evil", "other"):
        out = await call(cs.validate_service, name=name, compose=HOST_NET)
        assert out["ok"] is False, name


async def test_list_shows_which_services_may_use_host_networking(docker, monkeypatch):
    out = await call(cs.list_managed_services)
    assert out["host_network_allowed_for"] == []
    monkeypatch.setattr(config, "SERVICES_HOST_NETWORK", "tapo, demo")
    out = await call(cs.list_managed_services)
    assert out["host_network_allowed_for"] == ["demo", "tapo"]


async def test_a_wildcard_in_the_host_network_list_fails_loudly(docker, monkeypatch):
    monkeypatch.setattr(config, "SERVICES_HOST_NETWORK", "*")
    out = await call(cs.validate_service, name="demo", compose=HOST_NET)
    assert out["ok"] is False and "host-network" in out["error"]
