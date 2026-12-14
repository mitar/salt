"""
Unit tests for the docker_container state
"""

import pytest

import salt.loader
import salt.modules.dockermod as docker_mod
import salt.states.docker_container as docker_state
from tests.support.mock import patch

NAME = "foo"
TEMP_NAME = "temp-container"
NETWORK = "net1"
IMAGE_ID = "sha256:" + "0" * 64
EXISTING_ID = "a" * 64
TEMP_ID = "b" * 64


@pytest.fixture
def configure_loader_modules(minion_opts):
    utils = salt.loader.utils(minion_opts, whitelist=["args", "docker"])
    return {
        docker_mod: {"__context__": {"docker.docker_version": ""}, "__utils__": utils},
        docker_state: {"__opts__": {"test": False}, "__context__": {}},
    }


class FakeDocker:
    """
    Minimal in-memory stand-in for the docker execution module, tracking the containers which
    docker_container.running creates, inspects, removes, renames, starts and (dis)connects to
    networks.

    The existing container is described by the keyword arguments; everything not passed is left at
    a value which keeps it out of the comparison.
    """

    def __init__(
        self,
        command=None,
        hostname=None,
        networks=(),
        state="running",
        docker_version=(29, 1, 0),
    ):
        self.state = state
        self.docker_version = docker_version
        self.containers = {
            NAME: self._container(EXISTING_ID, NAME, command, hostname, networks),
        }

    @staticmethod
    def _container(container_id, name, command, hostname, networks):
        return {
            "Id": container_id,
            "Name": name,
            "Image": IMAGE_ID,
            # Docker derives the hostname from the short container ID when none is set explicitly.
            "Config": {"Cmd": command, "Hostname": hostname or container_id[:12]},
            "HostConfig": {},
            "NetworkSettings": {"Networks": {net: {} for net in networks}},
        }

    def inspect_container(self, name):
        return self.containers[name]

    def create(self, image, name=None, command=None, **kwargs):
        name = name or TEMP_NAME
        self.containers[name] = self._container(
            TEMP_ID, name, command, kwargs.get("hostname"), ()
        )
        return {"Id": TEMP_ID, "Name": name}

    def rm(self, name, **kwargs):
        return [self.containers.pop(name)["Id"]]

    def rename(self, name, new_name):
        self.containers[new_name] = self.containers.pop(name)
        self.containers[new_name]["Name"] = new_name
        return True

    def start(self, name):
        old_state, self.state = self.state, "running"
        return {"state": {"old": old_state, "new": self.state}}

    def connected(self, net_name):
        return [
            name
            for name, container in self.containers.items()
            if net_name in container["NetworkSettings"]["Networks"]
        ]

    def connect_container_to_network(self, container, net_name, **kwargs):
        self.containers[container]["NetworkSettings"]["Networks"][net_name] = {}

    def disconnect_container_from_network(self, container, net_name):
        del self.containers[container]["NetworkSettings"]["Networks"][net_name]

    @staticmethod
    def compare_container_networks(first, second):
        nets1 = first["NetworkSettings"]["Networks"]
        nets2 = second["NetworkSettings"]["Networks"]
        return {
            net_name: {
                "Connected": {"old": net_name in nets1, "new": net_name in nets2}
            }
            for net_name in set(nets1) ^ set(nets2)
        }

    def salt_functions(self):
        return {
            "config.option": lambda key: {},
            "docker.compare_container_networks": self.compare_container_networks,
            # The real comparison is used, reading containers through the patched
            # docker_mod.inspect_container.
            "docker.compare_containers": docker_mod.compare_containers,
            "docker.connect_container_to_network": self.connect_container_to_network,
            "docker.connected": self.connected,
            "docker.create": self.create,
            "docker.disconnect_container_from_network": self.disconnect_container_from_network,
            "docker.inspect_container": self.inspect_container,
            "docker.networks": lambda: [{"Name": NETWORK}],
            "docker.rename": self.rename,
            "docker.resolve_image_id": lambda image: IMAGE_ID,
            "docker.rm": self.rm,
            "docker.start": self.start,
            "docker.state": lambda name: self.state,
            "docker.version": lambda: {"VersionInfo": self.docker_version},
        }


@pytest.mark.parametrize("docker_version", [(24, 0, 7), (29, 1, 0)])
@pytest.mark.parametrize(
    "existing_hostname,hostname,replaced",
    [
        (None, None, False),
        ("web1", "web1", False),
        ("web1", "web2", True),
        (None, "web1", True),
        ("web1", None, True),
    ],
)
def test_running_hostname(docker_version, existing_hostname, hostname, replaced):
    """
    Hostname is compared unless both the state and the existing container leave it to Docker: the
    container must be replaced when an explicitly set hostname is added, changed or removed, but not
    because of the hostname Docker auto-assigns.
    """
    docker = FakeDocker(hostname=existing_hostname, docker_version=docker_version)
    kwargs = {"hostname": hostname} if hostname else {}
    with (
        patch.dict(docker_state.__dict__, {"__salt__": docker.salt_functions()}),
        patch.object(docker_mod, "inspect_container", docker.inspect_container),
    ):
        ret = docker_state.running(NAME, image="bar:latest", **kwargs)

    assert ret["result"] is True
    assert TEMP_NAME not in docker.containers
    if replaced:
        assert ret["changes"] == {
            "container": {
                "Config": {
                    "Hostname": {
                        "old": existing_hostname or EXISTING_ID[:12],
                        "new": hostname or TEMP_ID[:12],
                    }
                }
            },
            "container_id": {"removed": [EXISTING_ID], "added": TEMP_ID},
        }
        assert ret["comment"] == f"Replaced container '{NAME}'"
        assert docker.containers[NAME]["Id"] == TEMP_ID
        assert docker.containers[NAME]["Config"]["Hostname"] == (
            hostname or TEMP_ID[:12]
        )
    else:
        assert not ret["changes"]
        assert (
            ret["comment"] == f"Container '{NAME}' is already configured as specified"
        )
        assert docker.containers[NAME]["Id"] == EXISTING_ID


@pytest.mark.parametrize("docker_version", [(24, 0, 7), (29, 1, 0)])
def test_running_container_network_mode(docker_version):
    """
    A container which shares the network namespace of another container has the hostname (which is
    not a prefix of its own ID) and the domain name of that container. It must not be replaced
    because of them.
    """
    other_id = "c" * 64
    docker = FakeDocker(hostname=other_id[:12], docker_version=docker_version)
    docker.containers[NAME]["Config"]["Domainname"] = "example.com"
    with (
        patch.dict(docker_state.__dict__, {"__salt__": docker.salt_functions()}),
        patch.object(docker_mod, "inspect_container", docker.inspect_container),
    ):
        ret = docker_state.running(
            NAME, image="bar:latest", network_mode="container:other"
        )

    assert ret["result"] is True
    assert not ret["changes"]
    assert ret["comment"] == f"Container '{NAME}' is already configured as specified"
    assert TEMP_NAME not in docker.containers
    assert docker.containers[NAME]["Id"] == EXISTING_ID


@pytest.mark.parametrize(
    "existing_command,existing_networks,existing_state,change_keys,force_mod_watch",
    [
        pytest.param("sleep 600", [NETWORK], "running", set(), False, id="unchanged"),
        pytest.param("sleep 600", [], "running", {"container"}, True, id="networks"),
        pytest.param(
            "sleep 1200",
            [NETWORK],
            "running",
            {"container", "container_id"},
            False,
            id="replaced",
        ),
        pytest.param(
            "sleep 1200",
            [],
            "running",
            {"container", "container_id"},
            False,
            id="replaced-and-networks",
        ),
        pytest.param("sleep 600", [NETWORK], "stopped", {"state"}, False, id="started"),
        pytest.param(
            "sleep 600",
            [],
            "stopped",
            {"container", "state"},
            False,
            id="started-and-networks",
        ),
    ],
)
def test_running_force_mod_watch(
    existing_command, existing_networks, existing_state, change_keys, force_mod_watch
):
    """
    force_mod_watch must be returned only when the normal run only reconnected networks and so did
    not replace or restart the container, so that a watch requisite still triggers mod_watch.
    """
    docker = FakeDocker(
        command=existing_command, networks=existing_networks, state=existing_state
    )
    with (
        patch.dict(docker_state.__dict__, {"__salt__": docker.salt_functions()}),
        patch.object(docker_mod, "inspect_container", docker.inspect_container),
    ):
        ret = docker_state.running(
            NAME, image="bar:latest", command="sleep 600", networks=[NETWORK]
        )

    assert ret["result"] is True
    assert set(ret["changes"]) == change_keys
    assert ret.get("force_mod_watch", False) is force_mod_watch
    assert list(docker.containers[NAME]["NetworkSettings"]["Networks"]) == [NETWORK]
    assert docker.state == "running"


def test_running_force_mod_watch_test_mode():
    """
    In test mode the networks are not reconnected, so force_mod_watch must not be returned.
    """
    docker = FakeDocker(command="sleep 600")
    with (
        patch.dict(docker_state.__dict__, {"__salt__": docker.salt_functions()}),
        patch.dict(docker_state.__opts__, {"test": True}),
        patch.object(docker_mod, "inspect_container", docker.inspect_container),
    ):
        ret = docker_state.running(
            NAME, image="bar:latest", command="sleep 600", networks=[NETWORK]
        )

    assert ret["result"] is None
    assert set(ret["changes"]) == {"container"}
    assert "force_mod_watch" not in ret
    assert not docker.containers[NAME]["NetworkSettings"]["Networks"]


def test_mod_watch_signal_no_force_mod_watch():
    """
    A mod_watch run which sends a signal must not return force_mod_watch, which has a meaning only
    for the normal run.
    """
    docker = FakeDocker(command="sleep 600", networks=[NETWORK])
    salt_functions = docker.salt_functions()
    signals = []
    salt_functions["docker.signal"] = lambda name, signal: signals.append(
        (name, signal)
    )
    with (
        patch.dict(docker_state.__dict__, {"__salt__": salt_functions}),
        patch.object(docker_mod, "inspect_container", docker.inspect_container),
    ):
        ret = docker_state.mod_watch(
            NAME,
            sfun="running",
            image="bar:latest",
            command="sleep 600",
            networks=[NETWORK],
            watch_action="SIGHUP",
        )

    assert ret["result"] is True
    assert ret["changes"] == {"signal": "SIGHUP"}
    assert "force_mod_watch" not in ret
    assert signals == [(NAME, "SIGHUP")]
