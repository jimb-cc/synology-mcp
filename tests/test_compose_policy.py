"""The compose policy is the security boundary of the services tools."""

import pytest

from synology_mcp.compose_policy import (
    ExtraMount,
    Policy,
    check_compose,
    parse_extra_mounts,
    parse_host_network,
    parse_port_range,
    relative_path_error,
)

ROOT = "/volume1/docker/services/demo"
POLICY = Policy(service_dir=ROOT)


def svc(**service):
    service.setdefault("image", "nginx:alpine")
    service.setdefault("mem_limit", "64m")
    return {"services": {"web": service}}


def errors(compose, policy=POLICY):
    return check_compose(compose, policy).errors


def test_minimal_service_passes():
    result = check_compose(svc(), POLICY)
    assert result.ok and not result.warnings


def test_typical_service_passes():
    compose = {
        "services": {
            "app": {
                "build": {"context": ".", "dockerfile": "Dockerfile"},
                "environment": {"API_KEY": "${API_KEY}", "TZ": "Europe/London"},
                "env_file": ".env",
                "ports": ["8080:8000", {"target": 9000, "published": "8081"}],
                "volumes": ["./data:/data", "cache:/cache", "/tmp/scratch",
                            {"type": "bind", "source": "./conf", "target": "/conf", "read_only": True}],
                "restart": "unless-stopped",
                "mem_limit": "128m",
                "networks": ["backend"],
                "depends_on": ["db"],
                "healthcheck": {"test": ["CMD-SHELL", "wget -qO- http://localhost:8000/$PATH_"]},
                "security_opt": ["no-new-privileges:true"],
            },
            "db": {"image": "postgres:17", "deploy": {"resources": {"limits": {"memory": "200M"}}},
                   "volumes": ["dbdata:/var/lib/postgresql/data"], "networks": ["backend"]},
        },
        "volumes": {"cache": None, "dbdata": {}},
        "networks": {"backend": {"internal": True}},
    }
    result = check_compose(compose, POLICY)
    assert result.errors == []
    assert result.published_ports == [8080, 8081]
    assert sorted(result.bind_sources) == [f"{ROOT}/conf", f"{ROOT}/data"]


def test_missing_memory_limit_is_only_a_warning():
    result = check_compose({"services": {"web": {"image": "nginx"}}}, POLICY)
    assert result.ok and result.warnings


@pytest.mark.parametrize("key,value", [
    ("privileged", True),
    ("network_mode", "host"),
    ("pid", "host"),
    ("ipc", "host"),
    ("userns_mode", "host"),
    ("cap_add", ["SYS_ADMIN"]),
    ("devices", ["/dev/sda:/dev/sda"]),
    ("volumes_from", ["other"]),
    ("runtime", "sysbox"),
    ("sysctls", {"net.ipv4.ip_forward": 1}),
    ("cgroup_parent", "x"),
    ("extends", {"file": "/etc/x.yaml", "service": "a"}),
    ("container_name", "nas-mcp-mcp-1"),
    ("secrets", ["s"]),
    ("configs", ["c"]),
    ("links", ["x"]),
    ("device_cgroup_rules", ["c 1:3 mr"]),
    ("some_future_key", 1),
])
def test_keys_outside_the_allow_list_are_rejected(key, value):
    assert errors(svc(**{key: value})) == [f"services.web.{key} is not allowed"]


@pytest.mark.parametrize("volume", [
    "/var/run/docker.sock:/var/run/docker.sock",
    "/:/host",
    "/volume1:/nas:ro",
    "/volume1/docker/services:/all",
    "/volume1/docker/services/other/.env:/x",
    "/volume1/docker/services/demo-evil:/x",
    "../other:/x",
    "./data/../../other:/x",
    "./../../../etc:/x",
    "~/.ssh:/x",
    {"type": "bind", "source": "/etc", "target": "/x"},
    {"type": "bind", "source": "../other", "target": "/x"},
    {"type": "bind", "source": None, "target": "/x"},
])
def test_bind_mounts_outside_the_service_directory_are_rejected(volume):
    assert errors(svc(volumes=[volume]))


@pytest.mark.parametrize("volume", [
    "./data:/data",
    "./:/app",
    ".:/app:ro",
    f"{ROOT}/data:/data",
    "./a/b/../c:/c",
    {"type": "tmpfs", "target": "/tmp"},
])
def test_bind_mounts_inside_the_service_directory_are_allowed(volume):
    assert errors(svc(volumes=[volume])) == []


def test_bind_propagation_and_unknown_volume_options_are_rejected():
    assert errors(svc(volumes=[{"type": "bind", "source": "./d", "target": "/d",
                                "bind": {"propagation": "rshared"}}]))
    assert errors(svc(volumes=[{"type": "bind", "source": "./d", "target": "/d", "x": 1}]))
    assert errors(svc(volumes=[{"type": "cluster", "source": "x", "target": "/d"}]))
    assert errors(svc(volumes=["a:b:c:d"]))


def test_named_volumes_must_be_declared_and_plain():
    assert errors(svc(volumes=["data:/data"]))
    compose = svc(volumes=["data:/data"])
    compose["volumes"] = {"data": {"driver_opts": {"type": "none", "o": "bind", "device": "/etc"}}}
    assert errors(compose)
    compose["volumes"] = {"data": {"external": True}}
    assert errors(compose)
    compose["volumes"] = {"data": {"name": "nas-mcp_secret"}}
    assert errors(compose)
    compose["volumes"] = {"data": {"labels": {"a": "b"}}}
    assert errors(compose) == []


def test_extra_mounts_respect_read_only():
    policy = Policy(service_dir=ROOT, extra_mounts=(ExtraMount("/volume1/media", True),
                                                   ExtraMount("/volume1/scratch", False)))
    assert errors(svc(volumes=["/volume1/media/films:/films:ro"]), policy) == []
    assert errors(svc(volumes=["/volume1/media/films:/films"]), policy)
    assert errors(svc(volumes=["/volume1/scratch:/scratch"]), policy) == []
    assert errors(svc(volumes=["/volume1/mediaX:/x:ro"]), policy)
    assert errors(svc(volumes=[{"type": "bind", "source": "/volume1/media", "target": "/m",
                                "read_only": True}]), policy) == []


@pytest.mark.parametrize("port", [
    "80:80", "443:443", "5001:5001", "7999:80", "9000:80", "8990-9010:8990-9010",
    "8000-8500:8000-8500", "3000", 3000, "0.0.0.0::80", "abc:80",
    {"target": 80}, {"target": 80, "published": 80}, {"target": 80, "published": 8080, "x": 1},
])
def test_ports_outside_the_range_are_rejected(port):
    assert errors(svc(ports=[port]))


@pytest.mark.parametrize("port,expected", [
    ("8080:80", [8080]),
    ("127.0.0.1:8080:80/tcp", [8080]),
    ("8000-8002:8000-8002", [8000, 8001, 8002]),
    ({"target": 80, "published": "8999", "protocol": "tcp"}, [8999]),
])
def test_ports_inside_the_range_are_allowed(port, expected):
    result = check_compose(svc(ports=[port]), POLICY)
    assert result.errors == [] and result.published_ports == expected


@pytest.mark.parametrize("patch", [
    {"image": "${IMG}"},
    {"volumes": ["${HOSTPATH}:/x"]},
    {"volumes": ["./$DIR:/x"]},
    {"ports": ["${P}:80"]},
    {"env_file": "${F}"},
    {"build": {"context": "${CTX}"}},
    {"user": "${UID}"},
    {"networks": ["${NET}"]},
])
def test_interpolation_is_rejected_outside_safe_fields(patch):
    assert any("interpolation" in e for e in errors(svc(**patch)))


def test_interpolation_is_allowed_in_environment_command_and_labels():
    compose = svc(environment=["TOKEN=${TOKEN}"], command="run --key $KEY",
                  entrypoint=["sh", "-c", "echo $HOME"], labels={"a": "${B}"})
    assert errors(compose) == []


@pytest.mark.parametrize("build", [
    "/etc", "..", "../other", "https://github.com/x/y.git", "git@github.com:x/y.git",
    {"context": ".", "dockerfile": "../Dockerfile"},
    {"context": ".", "network": "host"},
    {"context": ".", "additional_contexts": {"x": "/etc"}},
    {"context": ".", "ssh": ["default"]},
    42,
])
def test_build_must_stay_inside_the_service_directory(build):
    assert errors({"services": {"web": {"build": build, "mem_limit": "1m"}}})


def test_env_file_must_stay_inside_the_service_directory():
    assert errors(svc(env_file="/etc/passwd"))
    assert errors(svc(env_file=["../other/.env"]))
    assert errors(svc(env_file=[{"path": "../x"}]))
    assert errors(svc(env_file=[".env", {"path": "extra.env", "required": False}])) == []


def test_networks_must_be_declared_local_bridges():
    assert errors(svc(networks=["nas-mcp_internal"]))
    compose = svc(networks=["net"])
    for bad in ({"external": True}, {"name": "nas-mcp_internal"}, {"driver": "host"},
                {"driver": "macvlan"}, {"driver_opts": {"parent": "eth0"}}):
        compose["networks"] = {"net": bad}
        assert errors(compose), bad
    compose["networks"] = {"net": {"driver": "bridge"}}
    assert errors(compose) == []
    assert errors(svc(networks={"default": {"aliases": ["x"]}})) == []
    assert errors(svc(networks={"default": {"ipv4_address": "10.0.0.2"}}))


def test_misc_restrictions():
    assert errors(svc(security_opt=["seccomp:unconfined"]))
    assert errors(svc(security_opt=["apparmor:unconfined"]))
    assert errors(svc(logging={"driver": "syslog", "options": {"syslog-address": "udp://x"}}))
    assert errors(svc(deploy={"mode": "global"}))
    assert errors(svc(deploy={"resources": {"limits": {"devices": []}}}))
    assert errors(svc(deploy={"resources": "lots"}))
    assert errors({"services": {"web": {"mem_limit": "1m"}}})  # no image or build
    assert errors({"name": "nas-mcp", **svc()})
    assert errors({"include": ["/etc/x.yaml"], **svc()})
    assert errors({"services": {}})
    assert errors({"services": {"web": "nginx"}})
    assert errors("services: {}")
    assert errors({"x-anything": {"a": 1}, **svc()}) == []


def test_relative_path_error():
    for good in ("Dockerfile", "src/app.py", "./a/b", "a/../b"):
        assert relative_path_error(good) is None
    for bad in ("", "/abs", "~/x", "../x", "a/../../x", "..", "a\\b", "a\x00b", None, 3):
        assert relative_path_error(bad)


def test_parsers():
    assert parse_port_range("8000-8999") == (8000, 8999)
    assert parse_port_range("9000") == (9000, 9000)
    with pytest.raises(ValueError):
        parse_port_range("9000-8000")
    assert parse_extra_mounts("") == ()
    assert parse_extra_mounts("/a/b/:ro, /c:rw,/d") == (
        ExtraMount("/a/b", True), ExtraMount("/c", False), ExtraMount("/d", True))
    with pytest.raises(ValueError):
        parse_extra_mounts("relative:ro")


# ── host networking: off unless the owner names the service ───────────────────
HOST_OK = Policy(service_dir=ROOT, host_network=True)


def test_host_networking_is_refused_by_default():
    assert errors(svc(network_mode="host")) == ["services.web.network_mode is not allowed"]


def test_host_networking_passes_for_an_approved_service_with_a_warning():
    result = check_compose(svc(network_mode="host"), HOST_OK)
    assert result.errors == []
    assert result.host_network_services == ["web"]
    assert result.as_dict()["host_network_services"] == ["web"]
    (warning,) = result.warnings
    assert "host networking" in warning and "port range is not enforced" in warning


@pytest.mark.parametrize("mode", [
    "bridge", "none", "container:nas-mcp-mcp-1", "service:other", "HOST", " host", ["host"], True,
    None, "${MODE}",
])
def test_only_the_literal_host_mode_is_accepted(mode):
    assert errors(svc(network_mode=mode), HOST_OK)


@pytest.mark.parametrize("key,value", [
    ("ports", ["8080:80"]),
    ("networks", ["default"]),
])
def test_host_networking_cannot_be_combined_with_ports_or_networks(key, value):
    assert errors(svc(network_mode="host", **{key: value}), HOST_OK) == [
        f"services.web.{key} cannot be combined with network_mode: host"
    ]


@pytest.mark.parametrize("key,value", [
    ("privileged", True),
    ("pid", "host"),
    ("ipc", "host"),
    ("cap_add", ["NET_ADMIN"]),
    ("devices", ["/dev/sda:/dev/sda"]),
])
def test_approval_for_host_networking_unlocks_nothing_else(key, value):
    assert errors(svc(network_mode="host", **{key: value}), HOST_OK) == [
        f"services.web.{key} is not allowed"
    ]


def test_bind_mount_rules_still_apply_with_host_networking():
    compose = svc(network_mode="host", volumes=["/var/run/docker.sock:/var/run/docker.sock"])
    assert errors(compose, HOST_OK)


def test_parse_host_network():
    assert parse_host_network("") == frozenset()
    assert parse_host_network(" tapo , other-svc ,") == frozenset({"tapo", "other-svc"})
    for bad in ("*", "tapo,*", "Tapo", "../x", "a b", "a_b"):
        with pytest.raises(ValueError):
            parse_host_network(bad)
