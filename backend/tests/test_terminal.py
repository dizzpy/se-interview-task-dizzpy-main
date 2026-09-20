import json
import types

import pytest

from app.resources import terminal
from app.services import lxd_client, terminal_policy
from tests.conftest import cookie_for, grant_access, make_container, make_user


class FakeResult:
    def __init__(self, exit_code=0, stdout="total 0\n", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def fake_exec(monkeypatch):
    calls = []
    result = types.SimpleNamespace(value=FakeResult())

    def exec_in_instance(client, lxd_name, argv):
        calls.append((lxd_name, argv))
        return {
            "exit_code": result.value.exit_code,
            "stdout": result.value.stdout,
            "stderr": result.value.stderr,
        }

    monkeypatch.setattr(lxd_client, "get_client", lambda: object())
    monkeypatch.setattr(lxd_client, "exec_in_instance", exec_in_instance)

    return types.SimpleNamespace(calls=calls, result=result)


# the rate limiter is process-wide in-memory state, so it has to be empty at the start of every test
@pytest.fixture(autouse=True)
def clear_rate_limit():
    terminal._recent_calls.clear()
    yield
    terminal._recent_calls.clear()


# rm is not on the allowlist, but the point here is that the check happens on the raw string before parsing
def test_rm_rf_is_rejected_before_shlex_ever_runs(monkeypatch):
    def explode(raw):
        raise AssertionError("shlex.split must not be reached")

    monkeypatch.setattr(terminal_policy, "parse", explode)

    with pytest.raises(terminal_policy.CommandRejected):
        terminal_policy.validate("rm -rf / ; echo done")


@pytest.mark.parametrize(
    "raw",
    [
        "ls; rm -rf /",
        "ls | cat",
        "ls & whoami",
        "echo $HOME",
        "echo `whoami`",
        "cat /etc/passwd > /tmp/out",
        "cat < /etc/passwd",
        "ls\nrm -rf /",
        "ls\rwhoami",
    ],
)
def test_a_shell_metacharacter_rejects_the_whole_string(raw):
    with pytest.raises(terminal_policy.CommandRejected):
        terminal_policy.validate(raw)


# the metacharacter check runs on the raw string, so it fires even when the rest of the line looks harmless
def test_a_metacharacter_is_rejected_regardless_of_what_follows_it():
    with pytest.raises(terminal_policy.CommandRejected):
        terminal_policy.validate("ls -la ; ls -la")


@pytest.mark.parametrize(
    "raw,argv",
    [
        ("ls -la", ["ls", "-la"]),
        ("ps aux", ["ps", "aux"]),
        ("cat /etc/hostname", ["cat", "/etc/hostname"]),
        ("df -h /", ["df", "-h", "/"]),
        ("echo 'hello world'", ["echo", "hello world"]),
        ("uname -a", ["uname", "-a"]),
    ],
)
def test_an_allowlisted_command_with_real_arguments_passes(raw, argv):
    assert terminal_policy.validate(raw) == argv


@pytest.mark.parametrize("raw", ["rm -rf /tmp", "sudo ls", "bash", "curl http://example.com"])
def test_a_command_off_the_allowlist_is_rejected_by_name(raw):
    with pytest.raises(terminal_policy.CommandRejected) as excinfo:
        terminal_policy.validate(raw)

    assert "not allowed" in excinfo.value.reason


@pytest.mark.parametrize("raw", ["", "   ", None, 42, "ls 'unclosed", "x" * 600])
def test_a_malformed_command_is_rejected_with_a_reason(raw):
    with pytest.raises(terminal_policy.CommandRejected) as excinfo:
        terminal_policy.validate(raw)

    assert excinfo.value.reason


def test_exec_runs_an_allowlisted_command_and_returns_its_output(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "ls -la"},
        cookies=cookie_for(db, user),
    )

    assert result.status_code == 200
    assert result.json["argv"] == ["ls", "-la"]
    assert result.json["exit_code"] == 0
    assert result.json["stdout"] == "total 0\n"
    assert fake_exec.calls == [("web-01", ["ls", "-la"])]


# the container is found by database id, the name the client sent is never what reaches pylxd
def test_the_instance_is_resolved_by_database_id_not_by_a_client_name(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "whoami", "name": "some-other-container"},
        cookies=cookie_for(db, user),
    )

    assert fake_exec.calls == [("web-01", ["whoami"])]


def test_a_rejected_command_never_reaches_lxd(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "rm -rf /"},
        cookies=cookie_for(db, user),
    )

    assert result.status_code == 400
    assert "not allowed" in result.json["description"]
    assert fake_exec.calls == []


def test_a_user_cannot_exec_into_a_container_they_do_not_have_access_to(client, db, fake_exec):
    owner = make_user(db, "owner@example.com")
    stranger = make_user(db, "stranger@example.com")
    container = make_container(db, "not-yours", owner["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "ls -la"},
        cookies=cookie_for(db, stranger),
    )

    assert result.status_code == 403
    assert fake_exec.calls == []


def test_a_granted_user_can_exec(client, db, fake_exec):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com")
    guest = make_user(db, "guest@example.com")
    container = make_container(db, "shared", owner["id"])
    grant_access(db, container["id"], guest["id"], admin["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "whoami"},
        cookies=cookie_for(db, guest),
    )

    assert result.status_code == 200


def test_exec_requires_a_session(client, db):
    assert client.simulate_post("/containers/1/exec", json={"command": "ls"}).status_code == 401


def test_exec_on_a_container_that_does_not_exist_is_a_404(client, db, fake_exec):
    user = make_user(db, "user@example.com")

    result = client.simulate_post(
        "/containers/999/exec", json={"command": "ls"}, cookies=cookie_for(db, user)
    )

    assert result.status_code == 404


def test_the_rate_limit_triggers_on_the_eleventh_call_within_a_minute(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    cookies = cookie_for(db, user)
    path = f"/containers/{container['id']}/exec"

    codes = [
        client.simulate_post(path, json={"command": "ls"}, cookies=cookies).status_code
        for _ in range(11)
    ]

    assert codes[:10] == [200] * 10
    assert codes[10] == 429
    assert len(fake_exec.calls) == 10


# the budget is per user, so one noisy account cannot lock everybody else out of the terminal
def test_the_rate_limit_is_counted_per_user(client, db, fake_exec):
    noisy = make_user(db, "noisy@example.com")
    quiet = make_user(db, "quiet@example.com")
    container = make_container(db, "web-01", noisy["id"])
    grant_access(db, container["id"], quiet["id"], noisy["id"])
    path = f"/containers/{container['id']}/exec"

    for _ in range(11):
        client.simulate_post(path, json={"command": "ls"}, cookies=cookie_for(db, noisy))

    result = client.simulate_post(path, json={"command": "ls"}, cookies=cookie_for(db, quiet))

    assert result.status_code == 200


# a rolling window, so the eleventh call succeeds once the first has aged out rather than on a bucket boundary
def test_the_window_rolls_rather_than_resetting_on_a_boundary():
    for _ in range(10):
        assert terminal._rate_limited(1, now=0.0) is False

    assert terminal._rate_limited(1, now=59.0) is True
    assert terminal._rate_limited(1, now=61.0) is False


def test_output_over_the_cap_is_truncated_with_a_notice(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    fake_exec.result.value = FakeResult(stdout="x" * (terminal.OUTPUT_LIMIT_BYTES + 5000))

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "cat /var/log/syslog"},
        cookies=cookie_for(db, user),
    )

    stdout = result.json["stdout"]
    assert stdout.endswith(terminal.TRUNCATION_NOTICE)
    assert len(stdout) == terminal.OUTPUT_LIMIT_BYTES + len(terminal.TRUNCATION_NOTICE)


def test_output_under_the_cap_is_returned_untouched(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    fake_exec.result.value = FakeResult(stdout="short output", stderr="a warning")

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "ls"},
        cookies=cookie_for(db, user),
    )

    assert result.json["stdout"] == "short output"
    assert result.json["stderr"] == "a warning"


def test_a_non_zero_exit_code_is_reported_rather_than_raised(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    fake_exec.result.value = FakeResult(exit_code=2, stdout="", stderr="No such file\n")

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "cat /nope"},
        cookies=cookie_for(db, user),
    )

    assert result.status_code == 200
    assert result.json["exit_code"] == 2
    assert result.json["stderr"] == "No such file\n"


def test_every_exec_writes_an_audit_row_with_the_argv_and_exit_code(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    fake_exec.result.value = FakeResult(exit_code=3)

    client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "ps aux"},
        cookies=cookie_for(db, user),
    )

    row = db.execute("SELECT * FROM audit_log WHERE action = 'container.exec'").fetchone()
    details = json.loads(row["details_json"])
    assert row["actor_user_id"] == user["id"]
    assert row["target_id"] == str(container["id"])
    assert details == {"argv": ["ps", "aux"], "exit_code": 3}


def test_a_rejected_command_is_audited_too(client, db, fake_exec):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "curl http://evil.example"},
        cookies=cookie_for(db, user),
    )

    row = db.execute("SELECT * FROM audit_log WHERE action = 'container.exec.rejected'").fetchone()
    details = json.loads(row["details_json"])
    assert details["command"] == "curl http://evil.example"
    assert "not allowed" in details["reason"]


def test_lxd_being_down_during_exec_returns_503(client, db, fake_exec, monkeypatch):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    def down(client_, name, argv):
        raise lxd_client.LXDUnavailable("socket missing")

    monkeypatch.setattr(lxd_client, "exec_in_instance", down)

    result = client.simulate_post(
        f"/containers/{container['id']}/exec",
        json={"command": "ls"},
        cookies=cookie_for(db, user),
    )

    assert result.status_code == 503


# the argv handed to lxd carries the timeout wrapper, which is what actually kills a hung process
def test_the_argv_sent_to_lxd_is_wrapped_in_a_container_side_timeout():
    wrapped = lxd_client._timeout_wrapped(["ls", "-la"])

    assert wrapped == ["timeout", "-k", "1", "5", "ls", "-la"]
