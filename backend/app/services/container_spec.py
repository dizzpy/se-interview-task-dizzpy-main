import re

# lxd's documented instance naming rule, letters digits and dashes only, no leading digit or dash, no trailing dash
LXD_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9-]{0,61}[a-zA-Z0-9]$|^[a-zA-Z]$")

MAX_NAME_LENGTH = 63


# raised with the full list of problems so a form can show every field at once instead of one per round trip
class SpecInvalid(Exception):
    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = errors


def validate_name(name):
    errors = []

    if not isinstance(name, str) or not name:
        return ["name is required"]

    if len(name) > MAX_NAME_LENGTH:
        errors.append(f"name must be at most {MAX_NAME_LENGTH} characters")

    if not LXD_NAME_RE.match(name):
        errors.append(
            "name must contain only letters, digits and dashes, "
            "start with a letter and not end with a dash"
        )

    return errors


# an int that arrived as a bool or a float string is a client bug, reject it rather than coercing it quietly
def _positive_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int):
        return None, [f"{field} must be a whole number"]
    if value < 1:
        return None, [f"{field} must be at least 1"]
    return value, []


# the pool the request named has to actually exist, otherwise lxd would fail later with a worse message
def _find_pool(capacity, storage_pool):
    for pool in capacity["storage_pools"]:
        if pool["name"] == storage_pool:
            return pool
    return None


# ram and cpu are bounded by what the host physically has, disk by what the chosen pool still has free
def validate_limits(spec, capacity):
    errors = []

    ram_mb, ram_errors = _positive_int(spec.get("ram_mb"), "ram_mb")
    errors.extend(ram_errors)
    if ram_mb is not None and ram_mb > capacity["memory"]["total_mb"]:
        errors.append(f"ram_mb exceeds host memory of {capacity['memory']['total_mb']} MB")

    cpu_cores, cpu_errors = _positive_int(spec.get("cpu_cores"), "cpu_cores")
    errors.extend(cpu_errors)
    if cpu_cores is not None and cpu_cores > capacity["cpu"]["total_cores"]:
        errors.append(f"cpu_cores exceeds host core count of {capacity['cpu']['total_cores']}")

    disk_gb, disk_errors = _positive_int(spec.get("disk_gb"), "disk_gb")
    errors.extend(disk_errors)

    pool = _find_pool(capacity, spec.get("storage_pool"))
    if pool is None:
        errors.append(f"unknown storage pool: {spec.get('storage_pool')!r}")
    elif disk_gb is not None and disk_gb > pool["free_gb"]:
        errors.append(f"disk_gb exceeds free space of {pool['free_gb']} GB in pool {pool['name']}")

    return errors


def validate_network(spec, capacity):
    network = spec.get("network")
    if network not in capacity["network_bridges"]:
        return [f"unknown network bridge: {network!r}"]
    return []


# an image is valid if the host actually holds it, either by alias or by fingerprint
def validate_image(spec, capacity):
    image = spec.get("image")
    if not isinstance(image, str) or not image:
        return ["image is required"]

    for candidate in capacity["images"]:
        if image == candidate["fingerprint"] or image in candidate["aliases"]:
            return []

    return [f"unknown image: {image!r}"]


# defaults are filled in before validation so an omitted pool or bridge is not reported as a missing field
def normalise(body, capacity):
    pools = capacity["storage_pools"]
    bridges = capacity["network_bridges"]

    return {
        "name": body.get("name"),
        "image": body.get("image"),
        "ram_mb": body.get("ram_mb"),
        "cpu_cores": body.get("cpu_cores"),
        "disk_gb": body.get("disk_gb"),
        "description": body.get("description"),
        "storage_pool": body.get("storage_pool") or (pools[0]["name"] if pools else None),
        "network": body.get("network") or (bridges[0] if bridges else None),
    }


# the single entry point the resource calls, every field is re-checked here regardless of what the ui did
def validate_create(body, capacity):
    spec = normalise(body, capacity)

    errors = []
    errors.extend(validate_name(spec["name"]))
    errors.extend(validate_image(spec, capacity))
    errors.extend(validate_limits(spec, capacity))
    errors.extend(validate_network(spec, capacity))

    if errors:
        raise SpecInvalid(errors)

    return spec


# a limit change re-runs exactly the same numeric checks, the name and image are not changeable here
def validate_limit_update(body, capacity, current_pool):
    spec = {
        "ram_mb": body.get("ram_mb"),
        "cpu_cores": body.get("cpu_cores"),
        "disk_gb": body.get("disk_gb"),
        "storage_pool": current_pool,
    }

    errors = validate_limits(spec, capacity)
    if errors:
        raise SpecInvalid(errors)

    return spec
