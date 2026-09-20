import pytest

from app.services.container_spec import (
    SpecInvalid,
    validate_create,
    validate_image,
    validate_limit_update,
    validate_limits,
    validate_name,
)
from tests.conftest import CAPACITY

VALID = {
    "name": "web-01",
    "image": "ubuntu/22.04",
    "ram_mb": 512,
    "cpu_cores": 1,
    "disk_gb": 5,
    "storage_pool": "default",
    "network": "lxdbr0",
}


def test_a_valid_spec_passes_and_comes_back_normalised():
    spec = validate_create(VALID, CAPACITY)

    assert spec["name"] == "web-01"
    assert spec["ram_mb"] == 512


@pytest.mark.parametrize(
    "name",
    ["web-01", "a", "abc", "web-server-01", "A1"],
)
def test_names_lxd_accepts(name):
    assert validate_name(name) == []


# lxd's own rule, a name that fails here would fail at create time with a worse error
@pytest.mark.parametrize(
    "name",
    [
        "1web",
        "-web",
        "web-",
        "web_01",
        "web.01",
        "web 01",
        "web/01",
        "",
        "a" * 64,
    ],
)
def test_names_lxd_rejects(name):
    assert validate_name(name) != []


def test_name_at_the_63_character_limit_is_allowed():
    assert validate_name("a" * 63) == []


def test_ram_above_host_memory_is_rejected():
    spec = dict(VALID, ram_mb=999999)

    errors = validate_limits(spec, CAPACITY)

    assert any("ram_mb exceeds host memory" in error for error in errors)


def test_cpu_above_host_core_count_is_rejected():
    spec = dict(VALID, cpu_cores=64)

    errors = validate_limits(spec, CAPACITY)

    assert any("cpu_cores exceeds host core count" in error for error in errors)


def test_disk_above_pool_free_space_is_rejected():
    spec = dict(VALID, disk_gb=500)

    errors = validate_limits(spec, CAPACITY)

    assert any("disk_gb exceeds free space" in error for error in errors)


@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_limits_are_rejected(value):
    assert validate_limits(dict(VALID, ram_mb=value), CAPACITY) != []


# a json body can carry a bool where an int belongs, and True would otherwise coerce to 1 core silently
def test_boolean_is_not_accepted_as_a_number():
    assert validate_limits(dict(VALID, cpu_cores=True), CAPACITY) != []


def test_string_number_is_rejected_rather_than_coerced():
    assert validate_limits(dict(VALID, ram_mb="512"), CAPACITY) != []


def test_unknown_storage_pool_is_rejected():
    assert validate_limits(dict(VALID, storage_pool="nope"), CAPACITY) != []


def test_unknown_network_bridge_is_rejected():
    with pytest.raises(SpecInvalid) as caught:
        validate_create(dict(VALID, network="br-nope"), CAPACITY)

    assert any("network bridge" in error for error in caught.value.errors)


def test_image_is_accepted_by_alias():
    assert validate_image({"image": "ubuntu/22.04"}, CAPACITY) == []


def test_image_is_accepted_by_fingerprint():
    fingerprint = CAPACITY["images"][0]["fingerprint"]

    assert validate_image({"image": fingerprint}, CAPACITY) == []


def test_image_the_host_does_not_have_is_rejected():
    assert validate_image({"image": "debian/12"}, CAPACITY) != []


# the create form should not have to send a pool or bridge when the host offers exactly one of each
def test_storage_pool_and_network_default_to_the_hosts_only_option():
    body = {k: v for k, v in VALID.items() if k not in ("storage_pool", "network")}

    spec = validate_create(body, CAPACITY)

    assert spec["storage_pool"] == "default"
    assert spec["network"] == "lxdbr0"


# every bad field is reported at once so a form can mark them all instead of one per submit
def test_all_errors_are_reported_together():
    body = dict(VALID, name="1bad", ram_mb=999999, cpu_cores=99)

    with pytest.raises(SpecInvalid) as caught:
        validate_create(body, CAPACITY)

    assert len(caught.value.errors) >= 3


def test_limit_update_reuses_the_same_numeric_checks():
    with pytest.raises(SpecInvalid):
        validate_limit_update({"ram_mb": 999999, "cpu_cores": 1, "disk_gb": 5}, CAPACITY, "default")


def test_limit_update_passes_for_values_within_the_host():
    spec = validate_limit_update({"ram_mb": 1024, "cpu_cores": 2, "disk_gb": 10}, CAPACITY, "default")

    assert spec["ram_mb"] == 1024
