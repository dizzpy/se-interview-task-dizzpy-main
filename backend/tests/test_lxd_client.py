import types

import pylxd
import pytest
from pylxd import exceptions as pylxd_exceptions

from app.services import lxd_client
from app.services.lxd_client import GB, MB, LXDUnavailable, host_capacity

# shapes below are copied from a real GET /1.0/resources on the dev host, not invented
FAKE_RESOURCES = {
    "memory": {"total": 6 * GB, "used": 2 * GB},
    "cpu": {"total": 4, "architecture": "aarch64", "sockets": []},
}


class FakePoolResources:
    def __init__(self, space):
        self.space = space

    def get(self):
        return self


class FakePool:
    def __init__(self, name, driver, total, used):
        self.name = name
        self.driver = driver
        self.resources = FakePoolResources({"total": total, "used": used})


class FakeImage:
    def __init__(self, aliases, fingerprint, description):
        self.aliases = [{"name": alias} for alias in aliases]
        self.fingerprint = fingerprint
        self.properties = {"description": description}


# stands in for pylxd.Client, only the attributes lxd_client actually touches exist here
def make_client(resources=None, pools=None, networks=None, images=None):
    client = types.SimpleNamespace()
    client.resources = FAKE_RESOURCES if resources is None else resources
    client.storage_pools = types.SimpleNamespace(all=lambda: pools or [])
    client.networks = types.SimpleNamespace(all=lambda: networks or [])
    client.images = types.SimpleNamespace(all=lambda: images or [])
    return client


def make_network(name, net_type, managed):
    return types.SimpleNamespace(name=name, type=net_type, managed=managed)


def test_memory_is_reported_in_mb_with_free_derived_from_total_minus_used():
    capacity = host_capacity(make_client())

    assert capacity["memory"]["total_mb"] == 6144
    assert capacity["memory"]["used_mb"] == 2048
    assert capacity["memory"]["free_mb"] == 4096


# lxd has reported used > total during hugepage accounting, free must not go negative and unbound a create form
def test_free_memory_never_goes_negative():
    resources = {"memory": {"total": 1 * GB, "used": 3 * GB}, "cpu": {"total": 2}}

    capacity = host_capacity(make_client(resources=resources))

    assert capacity["memory"]["free_mb"] == 0


def test_cpu_core_count_is_read_from_the_host():
    capacity = host_capacity(make_client())

    assert capacity["cpu"]["total_cores"] == 4
    assert capacity["cpu"]["architecture"] == "aarch64"


def test_storage_free_space_is_reported_per_pool_in_gb():
    pools = [FakePool("default", "dir", total=40 * GB, used=10 * GB)]

    capacity = host_capacity(make_client(pools=pools))

    assert capacity["storage_pools"] == [
        {"name": "default", "driver": "dir", "total_gb": 40, "used_gb": 10, "free_gb": 30}
    ]


# floor, never round up, offering a gigabyte the pool does not have is how a create silently fails later
def test_storage_free_space_rounds_down():
    pools = [FakePool("default", "dir", total=40 * GB, used=10 * GB - 1)]

    capacity = host_capacity(make_client(pools=pools))

    assert capacity["storage_pools"][0]["free_gb"] == 30


def test_only_managed_bridges_are_offered_as_networks():
    networks = [
        make_network("lxdbr0", "bridge", True),
        make_network("lo", "loopback", False),
        make_network("enp0s1", "physical", False),
        make_network("unmanaged-br", "bridge", False),
    ]

    capacity = host_capacity(make_client(networks=networks))

    assert capacity["network_bridges"] == ["lxdbr0"]


def test_images_expose_aliases_and_fingerprint():
    images = [FakeImage(["ubuntu/22.04"], "aec37ba53b45", "ubuntu 22.04 LTS arm64")]

    capacity = host_capacity(make_client(images=images))

    assert capacity["images"] == [
        {
            "aliases": ["ubuntu/22.04"],
            "fingerprint": "aec37ba53b45",
            "description": "ubuntu 22.04 LTS arm64",
        }
    ]


# an image pulled from a remote frequently has no local alias, it must still be selectable by fingerprint
def test_image_without_an_alias_is_still_listed():
    images = [FakeImage([], "aec37ba53b45", "ubuntu 22.04 LTS arm64")]

    capacity = host_capacity(make_client(images=images))

    assert capacity["images"][0]["aliases"] == []
    assert capacity["images"][0]["fingerprint"] == "aec37ba53b45"


# nothing about the host is hard-coded, a different host must produce different numbers from the same code
def test_capacity_tracks_the_host_it_is_given():
    resources = {"memory": {"total": 128 * GB, "used": 8 * GB}, "cpu": {"total": 64}}

    capacity = host_capacity(make_client(resources=resources))

    assert capacity["memory"]["total_mb"] == 128 * 1024
    assert capacity["cpu"]["total_cores"] == 64


def test_lxd_down_during_connect_raises_the_typed_exception(monkeypatch):
    monkeypatch.setenv("LXD_ENDPOINT", "https://127.0.0.1:8443")

    def refuse(**kwargs):
        raise pylxd_exceptions.ClientConnectionFailed("connection refused")

    monkeypatch.setattr(pylxd, "Client", refuse)

    with pytest.raises(LXDUnavailable):
        lxd_client.get_client()


# the socket path check has to come first, pylxd otherwise treats a missing path as an http url and fails obscurely
def test_missing_unix_socket_raises_the_typed_exception(monkeypatch):
    monkeypatch.setenv("LXD_ENDPOINT", "unix:///var/snap/lxd/common/lxd/does-not-exist.socket")

    with pytest.raises(LXDUnavailable) as caught:
        lxd_client.get_client()

    assert "does-not-exist.socket" in str(caught.value)


# a property that raises models lxd dying between the connect and the resources read
def test_lxd_going_down_mid_read_raises_the_typed_exception():
    class DyingClient:
        @property
        def resources(self):
            raise pylxd_exceptions.ClientConnectionFailed("socket closed")

    with pytest.raises(LXDUnavailable):
        host_capacity(DyingClient())


def test_a_socket_read_error_is_not_allowed_to_escape_as_oserror():
    class DyingClient:
        @property
        def resources(self):
            raise ConnectionResetError("connection reset by peer")

    with pytest.raises(LXDUnavailable):
        host_capacity(DyingClient())


def test_unix_scheme_is_stripped_because_pylxd_wants_a_bare_path():
    assert (
        lxd_client._normalise_endpoint("unix:///var/snap/lxd/common/lxd/unix.socket")
        == "/var/snap/lxd/common/lxd/unix.socket"
    )


def test_an_https_endpoint_is_passed_through_untouched():
    assert lxd_client._normalise_endpoint("https://10.0.0.5:8443") == "https://10.0.0.5:8443"


def test_mb_and_gb_constants_are_binary_not_decimal():
    assert MB == 1024 * 1024
    assert GB == 1024 * 1024 * 1024


# an action string arrives from a client, it must never be able to select an arbitrary method on the instance
@pytest.mark.parametrize("action", ["destroy", "delete", "__class__", "publish", ""])
def test_an_action_outside_the_allowlist_never_reaches_pylxd(action):
    def exploding_get(client, name):
        raise AssertionError("get_instance must not be called for a rejected action")

    with pytest.raises(lxd_client.LXDOperationFailed):
        lxd_client.run_action(exploding_get, "web-01", action)


def test_every_allowed_action_is_a_real_pylxd_instance_method():
    from pylxd.models import Instance

    for action in lxd_client.INSTANCE_ACTIONS:
        assert hasattr(Instance, action), f"pylxd has no {action}()"


# capacity is reported in mebibytes, so sending decimal MB to lxd would under-allocate by about five percent
def test_limits_are_sent_as_binary_units():
    assert lxd_client._memory_limit(512) == "512MiB"
    assert lxd_client._disk_limit(5) == "5GiB"


def test_a_64_character_hex_image_is_treated_as_a_fingerprint():
    fingerprint = "a" * 64

    assert lxd_client._image_source(fingerprint) == {"type": "image", "fingerprint": fingerprint}


def test_anything_else_is_treated_as_an_image_alias():
    assert lxd_client._image_source("ubuntu/22.04") == {"type": "image", "alias": "ubuntu/22.04"}


def test_instance_uuid_reads_the_volatile_uuid_lxd_assigns():
    instance = types.SimpleNamespace(expanded_config={"volatile.uuid": "4ada2e4a-614d"})

    assert lxd_client.instance_uuid(instance) == "4ada2e4a-614d"


# lxd echoes limits back in whatever unit they were written in, so both suffix families have to parse
@pytest.mark.parametrize(
    "value,expected",
    [
        ("512MiB", 512 * MB),
        ("5GiB", 5 * GB),
        ("1024", 1024),
        ("2GB", 2_000_000_000),
        ("1.5GiB", int(1.5 * GB)),
        (None, 0),
        ("", 0),
        ("unlimited", 0),
    ],
)
def test_a_limit_string_parses_to_bytes(value, expected):
    assert lxd_client.parse_size_to_bytes(value) == expected


# limits.cpu is either a count or a pinned cpuset, and the percentage denominator needs a number either way
@pytest.mark.parametrize(
    "value,expected",
    [("2", 2), ("0-3", 4), ("0,2", 2), ("0-1,4", 3), (None, 0), ("", 0)],
)
def test_a_cpu_limit_parses_to_a_core_count(value, expected):
    assert lxd_client.parse_cpu_cores(value) == expected


# stands in for pylxd's InstanceState, which is an attribute dict over the /state response
def make_state(**overrides):
    payload = {
        "status": "Running",
        "status_code": 103,
        "cpu": {"usage": 206064708000},
        "memory": {"usage": 512 * MB, "total": 0},
        "disk": {},
        "processes": 56,
        "network": {
            "eth0": {"counters": {"bytes_received": 1000, "bytes_sent": 500}},
            "lo": {"counters": {"bytes_received": 99, "bytes_sent": 99}},
        },
    }
    payload.update(overrides)
    return types.SimpleNamespace(**payload)


def make_instance(state=None, config=None, devices=None):
    instance = types.SimpleNamespace(
        name="web-01",
        expanded_config={"volatile.uuid": "uuid-1", **(config or {})},
        expanded_devices=devices or {"root": {"pool": "default"}},
    )
    instance.state = lambda: state or make_state()
    return instance


def test_instance_metrics_reads_the_counters_lxd_reports():
    metrics = lxd_client.instance_metrics(make_instance())

    assert metrics["lxd_uuid"] == "uuid-1"
    assert metrics["state_code"] == 103
    assert metrics["cpu_usage_ns"] == 206064708000
    assert metrics["mem_used_mb"] == 512
    assert metrics["procs"] == 56


# loopback traffic never leaves the container, counting it would inflate every network chart
def test_loopback_traffic_is_excluded_from_the_network_totals():
    metrics = lxd_client.instance_metrics(make_instance())

    assert metrics["rx_bytes"] == 1000
    assert metrics["tx_bytes"] == 500


# state.memory.total is 0 on a host without memory accounting, so the configured limit is the honest denominator
def test_the_memory_limit_prefers_the_configured_value():
    instance = make_instance(config={"limits.memory": "1GiB"})

    assert lxd_client.instance_metrics(instance)["mem_limit_mb"] == 1024


def test_the_memory_limit_falls_back_to_what_lxd_reports():
    state = make_state(memory={"usage": 100 * MB, "total": 2 * GB})

    assert lxd_client.instance_metrics(make_instance(state=state))["mem_limit_mb"] == 2048


def test_the_disk_limit_comes_from_the_root_device_size():
    instance = make_instance(devices={"root": {"pool": "default", "size": "5GiB"}})

    assert lxd_client.instance_metrics(instance)["disk_limit_mb"] == 5120


# a dir-backed pool reports no disk usage at all, which must read as zero rather than raise
def test_a_pool_that_reports_no_disk_usage_reads_as_zero():
    assert lxd_client.instance_metrics(make_instance())["disk_used_mb"] == 0


def test_a_stopped_instance_still_produces_a_full_set_of_metrics():
    state = make_state(
        status="Stopped",
        status_code=102,
        cpu={},
        memory={},
        network={},
        processes=0,
    )

    metrics = lxd_client.instance_metrics(make_instance(state=state))

    assert metrics["state_code"] == 102
    assert metrics["cpu_usage_ns"] == 0
    assert metrics["mem_used_mb"] == 0
    assert metrics["rx_bytes"] == 0


# a container must be unprivileged and un-nested because this app says so, not because lxd currently defaults that
# way, so both keys are asserted on the config that actually reaches pylxd
def captured_create_config(**overrides):
    spec = {
        "name": "web-01",
        "image": "ubuntu/22.04",
        "ram_mb": 512,
        "cpu_cores": 1,
        "disk_gb": 5,
        "storage_pool": "default",
        "network": "lxdbr0",
    }
    spec.update(overrides)

    captured = {}

    def create(config, wait=False):
        captured.update(config)
        return types.SimpleNamespace(name=config["name"])

    client = types.SimpleNamespace(instances=types.SimpleNamespace(create=create))
    lxd_client.create_instance(client, spec)
    return captured


def test_create_marks_the_container_unprivileged_and_unnested():
    config = captured_create_config()["config"]

    assert config["security.privileged"] == "false"
    assert config["security.nesting"] == "false"


# the strings matter, lxd reads these as config values and a python bool would serialise to "True"
def test_the_security_flags_are_lowercase_strings_lxd_accepts():
    config = captured_create_config()["config"]

    for key in ("security.privileged", "security.nesting"):
        assert isinstance(config[key], str), f"{key} must be a string, not {type(config[key])}"
        assert config[key] == "false"


def test_create_still_sends_the_limits_alongside_the_security_flags():
    config = captured_create_config(ram_mb=1024, cpu_cores=2)["config"]

    assert config["limits.memory"] == "1024MiB"
    assert config["limits.cpu"] == "2"
