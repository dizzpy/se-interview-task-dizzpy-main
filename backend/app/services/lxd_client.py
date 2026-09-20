import contextlib
import os
import re

import pylxd
from pylxd import exceptions as pylxd_exceptions

MB = 1024 * 1024
GB = 1024 * 1024 * 1024

# lifecycle verbs this app is willing to perform, anything else is rejected before it reaches pylxd
INSTANCE_ACTIONS = ("start", "stop", "restart", "freeze", "unfreeze")

_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")

# lxd accepts both decimal and binary suffixes in limits, so a value read back can be written either way
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*$")
_SIZE_UNITS = {
    "": 1,
    "B": 1,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
}

# a dead socket must fail fast, but lxd holds the connection open for the whole of a create, so reads wait longer
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_READ_TIMEOUT = 180


# the one exception type the rest of the app handles, so no caller ever imports pylxd to catch an error
class LXDUnavailable(Exception):
    pass


# lxd is reachable but the instance is not there, distinct from lxd being down so callers can 404 not 503
class LXDNotFound(Exception):
    pass


# lxd is reachable and refused the request, a duplicate name or an invalid limit, which is a 4xx not a 5xx
class LXDOperationFailed(Exception):
    pass


# one translation point from pylxd's exception tree to ours, so every operation below fails the same way
@contextlib.contextmanager
def _lxd_errors(what):
    try:
        yield
    except pylxd_exceptions.NotFound as exc:
        raise LXDNotFound(f"{what}: not found in lxd") from exc
    except pylxd_exceptions.ClientConnectionFailed as exc:
        raise LXDUnavailable(f"{what}: cannot reach lxd: {exc}") from exc
    except pylxd_exceptions.LXDAPIException as exc:
        raise LXDOperationFailed(f"{what}: lxd refused the request: {exc}") from exc
    except OSError as exc:
        raise LXDUnavailable(f"{what}: cannot reach lxd: {exc}") from exc


# .env writes the socket as a url, pylxd wants a bare filesystem path for unix sockets and a url otherwise
def _normalise_endpoint(raw):
    if raw.startswith("unix://"):
        return raw[len("unix://") :]
    return raw


# a fresh client per call on purpose, pylxd caches /1.0/resources on the instance and we want live numbers
def get_client():
    endpoint = _normalise_endpoint(os.environ.get("LXD_ENDPOINT", ""))

    # pylxd silently treats a missing socket path as an http url, so check it here and fail with a clear message
    if endpoint.startswith("/") and not os.path.exists(endpoint):
        raise LXDUnavailable(f"lxd socket not found at {endpoint}")

    verify = os.environ.get("LXD_VERIFY_CERT", "true").lower() != "false"
    timeout = (
        int(os.environ.get("LXD_CONNECT_TIMEOUT_SECONDS", DEFAULT_CONNECT_TIMEOUT)),
        int(os.environ.get("LXD_READ_TIMEOUT_SECONDS", DEFAULT_READ_TIMEOUT)),
    )

    try:
        return pylxd.Client(endpoint=endpoint or None, verify=verify, timeout=timeout)
    except (pylxd_exceptions.ClientConnectionFailed, pylxd_exceptions.LXDAPIException) as exc:
        raise LXDUnavailable(f"cannot reach lxd at {endpoint}: {exc}") from exc
    except OSError as exc:
        raise LXDUnavailable(f"cannot reach lxd at {endpoint}: {exc}") from exc


# floor division everywhere below, a create form must never offer more headroom than the host actually has
def _memory_capacity(resources):
    memory = resources.get("memory", {})
    total = memory.get("total", 0)
    used = memory.get("used", 0)
    return {
        "total_mb": total // MB,
        "used_mb": used // MB,
        "free_mb": max(total - used, 0) // MB,
    }


def _cpu_capacity(resources):
    cpu = resources.get("cpu", {})
    return {
        "total_cores": cpu.get("total", 0),
        "architecture": cpu.get("architecture"),
    }


# storage lives per pool rather than per host, a container's root disk is allocated out of exactly one of these
def _storage_capacity(client):
    pools = []
    for pool in client.storage_pools.all():
        space = pool.resources.get().space
        total = space.get("total", 0)
        used = space.get("used", 0)
        pools.append(
            {
                "name": pool.name,
                "driver": pool.driver,
                "total_gb": total // GB,
                "used_gb": used // GB,
                "free_gb": max(total - used, 0) // GB,
            }
        )
    return pools


# only managed bridges can be attached to a new container, physical and loopback interfaces are not choices
def _network_bridges(client):
    return [net.name for net in client.networks.all() if net.type == "bridge" and net.managed]


# an image pulled from a remote often has no local alias, so the fingerprint is the only reliable handle
def _image_choices(client):
    images = []
    for image in client.images.all():
        aliases = [alias.get("name") for alias in image.aliases if alias.get("name")]
        images.append(
            {
                "aliases": aliases,
                "fingerprint": image.fingerprint,
                "description": image.properties.get("description"),
            }
        )
    return images


# every number here is read from lxd at call time, nothing about the host is hard-coded anywhere in this file
def host_capacity(client):
    try:
        resources = client.resources
        return {
            "memory": _memory_capacity(resources),
            "cpu": _cpu_capacity(resources),
            "storage_pools": _storage_capacity(client),
            "network_bridges": _network_bridges(client),
            "images": _image_choices(client),
        }
    except (pylxd_exceptions.ClientConnectionFailed, pylxd_exceptions.LXDAPIException) as exc:
        raise LXDUnavailable(f"lxd stopped responding while reading capacity: {exc}") from exc
    except OSError as exc:
        raise LXDUnavailable(f"lxd stopped responding while reading capacity: {exc}") from exc


# lxd generates this once and keeps it across renames, which is why the containers table is keyed on it
def instance_uuid(instance):
    return instance.expanded_config.get("volatile.uuid")


# capacity reports mebibytes, so limits must be sent as MiB/GiB or every limit would be about 5 percent short
def _memory_limit(ram_mb):
    return f"{ram_mb}MiB"


def _disk_limit(disk_gb):
    return f"{disk_gb}GiB"


# a 64 character hex string is a fingerprint, anything else is an alias like ubuntu/22.04
def _image_source(image):
    if _FINGERPRINT_RE.match(image):
        return {"type": "image", "fingerprint": image}
    return {"type": "image", "alias": image}


def _instance_summary(instance):
    return {
        "lxd_name": instance.name,
        "lxd_uuid": instance_uuid(instance),
        "status": instance.status,
        "limits": {
            "memory": instance.expanded_config.get("limits.memory"),
            "cpu": instance.expanded_config.get("limits.cpu"),
            "disk": instance.expanded_devices.get("root", {}).get("size"),
        },
    }


def list_instances(client):
    with _lxd_errors("listing instances"):
        return [_instance_summary(instance) for instance in client.instances.all()]


def get_instance(client, lxd_name):
    with _lxd_errors(f"reading instance {lxd_name}"):
        return client.instances.get(lxd_name)


# the root disk size is recorded even on a dir pool that will not enforce it, because quota counts allocation
def create_instance(client, spec):
    config = {
        "name": spec["name"],
        "source": _image_source(spec["image"]),
        "config": {
            "limits.memory": _memory_limit(spec["ram_mb"]),
            "limits.cpu": str(spec["cpu_cores"]),
            # stated rather than inherited, so the guarantee belongs to this app and not to whatever the host
            # profile or a future lxd release happens to default to
            "security.privileged": "false",
            "security.nesting": "false",
        },
        "devices": {
            "root": {
                "type": "disk",
                "path": "/",
                "pool": spec["storage_pool"],
                "size": _disk_limit(spec["disk_gb"]),
            },
            "eth0": {
                "type": "nic",
                "nictype": "bridged",
                "parent": spec["network"],
                "name": "eth0",
            },
        },
    }

    with _lxd_errors(f"creating instance {spec['name']}"):
        return client.instances.create(config, wait=True)


# the verb is checked against INSTANCE_ACTIONS first so a client string never selects a method by name alone
def run_action(client, lxd_name, action):
    if action not in INSTANCE_ACTIONS:
        raise LXDOperationFailed(f"unsupported action: {action}")

    instance = get_instance(client, lxd_name)
    with _lxd_errors(f"running {action} on {lxd_name}"):
        getattr(instance, action)(wait=True)
    return instance


# limits.memory and limits.cpu apply live, the root disk size only takes effect on the next start
def update_limits(client, lxd_name, ram_mb, cpu_cores, disk_gb):
    instance = get_instance(client, lxd_name)

    with _lxd_errors(f"updating limits on {lxd_name}"):
        instance.config["limits.memory"] = _memory_limit(ram_mb)
        instance.config["limits.cpu"] = str(cpu_cores)
        root = dict(instance.expanded_devices.get("root", {}))
        root["size"] = _disk_limit(disk_gb)
        instance.devices["root"] = root
        instance.save(wait=True)
    return instance


# lxd refuses to delete a running instance, so stop it first rather than making the caller sequence it
def delete_instance(client, lxd_name):
    instance = get_instance(client, lxd_name)

    with _lxd_errors(f"deleting instance {lxd_name}"):
        if instance.status.lower() != "stopped":
            instance.stop(wait=True, force=True)
        instance.delete(wait=True)


# the exec command runs as an unprivileged uid inside the container, never as root, even for a read-only command
EXEC_UID = 1000
EXEC_GID = 1000

EXEC_TIMEOUT_SECONDS = 5

# SIGKILL follows a second after SIGTERM so a process that ignores the polite signal still dies inside the container
EXEC_KILL_GRACE_SECONDS = 1


# pylxd blocks until the operation finishes with no timeout of its own, so the limit is enforced container-side
def _timeout_wrapped(argv):
    return ["timeout", "-k", str(EXEC_KILL_GRACE_SECONDS), str(EXEC_TIMEOUT_SECONDS), *argv]


# takes an argv list and nothing else, there is no shell here and no string for a caller to inject into
def exec_in_instance(client, lxd_name, argv):
    instance = get_instance(client, lxd_name)

    with _lxd_errors(f"executing in {lxd_name}"):
        result = instance.execute(
            _timeout_wrapped(argv),
            user=EXEC_UID,
            group=EXEC_GID,
            environment={},
        )

    return {"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr}


# returns bytes, or 0 when the limit is unset, so callers never have to special-case a missing string
def parse_size_to_bytes(value):
    if not value:
        return 0

    match = _SIZE_RE.match(str(value))
    if match is None:
        return 0

    multiplier = _SIZE_UNITS.get(match.group(2).upper())
    if multiplier is None:
        return 0

    return int(float(match.group(1)) * multiplier)


# limits.cpu is either a count ("2") or a pinned cpuset ("0-1,3"), and both have to reduce to a core count
def parse_cpu_cores(value):
    if not value:
        return 0

    text = str(value).strip()
    if text.isdigit():
        return int(text)

    cores = 0
    for part in text.split(","):
        bounds = part.split("-")
        if len(bounds) == 2 and bounds[0].strip().isdigit() and bounds[1].strip().isdigit():
            cores += int(bounds[1]) - int(bounds[0]) + 1
        elif part.strip().isdigit():
            cores += 1
    return cores


# lo is excluded because loopback traffic never leaves the container and would inflate every chart
def _network_counters(state):
    rx = 0
    tx = 0
    for name, interface in (getattr(state, "network", None) or {}).items():
        if name == "lo":
            continue
        counters = interface.get("counters", {})
        rx += counters.get("bytes_received", 0) or 0
        tx += counters.get("bytes_sent", 0) or 0
    return rx, tx


# a dir-backed pool reports no disk usage at all, which reads as 0 rather than as a missing sample
def _disk_used_bytes(state):
    disk = getattr(state, "disk", None) or {}
    root = disk.get("root", {})
    return root.get("usage", 0) or 0


def _memory_used_bytes(state):
    memory = getattr(state, "memory", None) or {}
    return memory.get("usage", 0) or 0


# the configured limit is the honest denominator, state.memory.total is 0 on hosts without memory accounting
def _memory_limit_bytes(instance, state):
    configured = parse_size_to_bytes(instance.expanded_config.get("limits.memory"))
    if configured:
        return configured

    memory = getattr(state, "memory", None) or {}
    return memory.get("total", 0) or 0


# one instance's raw counters, cpu is left as cumulative nanoseconds because a percentage needs two samples
def instance_metrics(instance):
    state = instance.state()
    rx, tx = _network_counters(state)
    root = instance.expanded_devices.get("root", {})

    return {
        "lxd_name": instance.name,
        "lxd_uuid": instance_uuid(instance),
        "status": state.status,
        "state_code": state.status_code,
        "cpu_usage_ns": (getattr(state, "cpu", None) or {}).get("usage", 0) or 0,
        "cpu_cores": parse_cpu_cores(instance.expanded_config.get("limits.cpu")),
        "mem_used_mb": _memory_used_bytes(state) // MB,
        "mem_limit_mb": _memory_limit_bytes(instance, state) // MB,
        "disk_used_mb": _disk_used_bytes(state) // MB,
        "disk_limit_mb": parse_size_to_bytes(root.get("size")) // MB,
        "rx_bytes": rx,
        "tx_bytes": tx,
        "procs": getattr(state, "processes", 0) or 0,
        "image": instance.expanded_config.get("volatile.base_image"),
        "storage_pool": root.get("pool"),
        "network": instance.expanded_devices.get("eth0", {}).get("network"),
    }


# one state call per instance, which is N+1 requests but the only way lxd exposes per-instance counters
def list_instance_metrics(client):
    with _lxd_errors("polling instance metrics"):
        return [instance_metrics(instance) for instance in client.instances.all()]
