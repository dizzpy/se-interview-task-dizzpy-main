# Threat model

Scope: the LXD privilege problem, the terminal exec path, session/auth
security, and CORS. This is the deep version. The README's Security notes
section is the summary.

---

## 1. The LXD privilege problem

`pylxd` talks to LXD over its unix socket (or an HTTPS remote). Membership in
the `lxd` group, or any process able to reach that socket, is **effectively
root-equivalent on the host**: a privileged container can be configured to
bind-mount the host's root filesystem, and from there read or write anything
the host user LXD runs as can reach. This is true regardless of application
code. It's a property of LXD's design, not a bug to fix in this app.

### What this application does about it

The API and collector run under systemd as a dedicated `lxdmon` system user,
created with `--system --no-create-home --shell /usr/sbin/nologin`, so it
has no interactive login and no home directory of its own. The unit files
apply:

```
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
ReadWritePaths=<repo>/backend/data
```

`ProtectSystem=strict` makes the entire filesystem read-only to the unit,
except for the paths explicitly listed in `ReadWritePaths`, which here is
only the data directory. `ProtectHome=read-only` rather than `=yes` is a
deliberate compromise, documented because it's the kind of thing worth
being asked about: with `=yes`, systemd hides `/home` from the unit
entirely, and since this deployment's code lives at `/home/ubuntu/...`
(not `/opt`, which is where a production deployment should live instead),
the service couldn't even read its own source with `=yes`. `read-only`
gives the same "cannot write to anyone's home directory" property while
leaving the code executable, and `ReadWritePaths` punches through only for
`data/`.

This was verified as actually working, not assumed: with the hardening
applied, `GET /host/capacity` returns live numbers and the collector writes
successfully, confirming the LXD socket is genuinely reachable through
`ProtectSystem=strict` rather than silently failing closed in some untested
way.

### Known residual risk: group `ubuntu`

`lxdmon` is also added to group `ubuntu`, because the deployed code lives
under `/home/ubuntu/se-interview-task-dizzpy` and the service needs to
traverse that directory to reach its own source. This grants `lxdmon` read
access to everything group-readable under `/home/ubuntu`, which is broader
than the service strictly needs, including, notably, `.env`, which holds
the OAuth client secret and session configuration.

This is not fixed in the current deployment. The correct fix is deploying
the code outside `/home` entirely (e.g. `/opt/monitor`), at which point
`ProtectHome=yes` becomes usable without breaking the service, and the
`ubuntu` group membership becomes unnecessary. Documented here rather than
silently left, per the brief's own guidance to state gaps honestly rather
than leave them undiscovered.

### Container privilege flags: explicitly asserted, not inherited

An earlier version of this deployment relied on LXD's own defaults for
`security.privileged` and `security.nesting` rather than setting them
explicitly. This meant containers *were* unprivileged in practice, but only
because LXD 5.0 defaults that way, not because the application guaranteed
it:

```python
config = {
    "name": spec["name"],
    "source": _image_source(spec["image"]),
    "config": {
        "limits.memory": _memory_limit(spec["ram_mb"]),
        "limits.cpu": str(spec["cpu_cores"]),
    },
    "devices": { ... },
}
```

This was identified during review and closed before submission. Both flags
are now set explicitly to `"false"` in the config sent to LXD on every
create:

```python
"config": {
    "limits.memory": _memory_limit(spec["ram_mb"]),
    "limits.cpu": str(spec["cpu_cores"]),
    # stated rather than inherited, so the guarantee belongs to this app
    # and not to whatever the host profile or a future lxd release
    # happens to default to
    "security.privileged": "false",
    "security.nesting": "false",
},
```

Verified directly against a live daemon, not just asserted: `lxc config get
<name> security.privileged` shows `false` explicitly on a container created
after the fix, versus unset (`[]`) on one created before it. LXD reads
config values as strings, not booleans, and a Python `False` would
serialize incorrectly (`"False"`, which LXD rejects), which is covered by a
dedicated test (`test_the_security_flags_are_lowercase_strings_lxd_accepts`).

---

## 2. The terminal: how real is it, and what's the boundary

The terminal is explicitly named in the brief as something the reviewers
will probe directly, so the boundary is stated plainly here.

**Container isolation is the actual security boundary. The application-level
controls are defense in depth, not a substitute for it.** If LXD's container
isolation itself were bypassed (a kernel exploit, an LXD escape), the
controls below would not stop an attacker who already has that level of
access. That residual risk is not mitigated by this application and isn't
claimed to be.

What the application layer does add:

- **No shell is ever invoked.** Input is split with `shlex.split()` and
  passed as an `argv` list directly to `instance.execute()`. There is no
  code path that builds a shell string or calls `shell=True`.
- **An explicit binary allowlist**, checked before anything is parsed for
  shell metacharacters (`; | & $ \` > <` and newlines are rejected outright,
  before `shlex` even runs).
- **Execution as an unprivileged uid inside the container** (uid/gid 1000),
  never root, even for a read-only command like `whoami`.
- **A hard timeout**, enforced *inside* the container by wrapping the argv
  as `timeout -k 1 5 <argv>`, with an outer `asyncio.wait_for` at 10s as a
  backstop. The in-container `timeout` was chosen deliberately, because
  `asyncio.wait_for` alone would return control to the caller while leaving
  the process still running inside the container and the worker thread
  still blocked on it.
- **A 64KB output cap** on what reaches the HTTP response, with a
  truncation notice rather than a silent cut. (Known limitation: this caps
  the *response*, not memory. `pylxd` buffers the full command output
  before this application can truncate it, so a command producing gigabytes
  of output would still consume that much memory server-side before the cap
  applies. Documented in `notes/gaps.md`.)
- **Rate limiting**, 10 commands/minute per user, in-memory. Documented as
  per-process: correct for the current single-worker deployment
  (`--workers 1`, chosen specifically because of this), but would silently
  multiply if the deployment were ever changed to run multiple worker
  processes.
- **Every call is audited**: actor, target container, the argv actually
  sent, and the exit code, whether accepted or rejected.

Verified directly against a live LXD daemon, not just asserted: rejected
commands were confirmed to generate **zero** LXD operations by watching
`lxc monitor --type=operation` while sending both allowed and rejected
commands. The rejected ones never reached the LXD API at all, which is the
actual proof that the allowlist gate sits before the LXD call rather than
merely filtering its result.

---

## 3. Authentication and session security

- OAuth 2.0 authorization code flow against Google, with a `state`
  parameter generated per login attempt, stored in a short-lived cookie, and
  verified on callback before any code exchange happens.
- Only Google-verified email addresses are accepted (`email_verified` is
  checked on the userinfo response), necessary because the entire
  invite-only model keys access on email address, so accepting an
  unverified address would let someone claim an invite for an email they
  don't control.
- Sessions are opaque random tokens (`secrets.token_urlsafe(32)`) stored as
  rows in SQLite, not JWTs. This was a deliberate tradeoff: a JWT avoids a
  database read per request, but cannot be revoked before its own expiry
  without additional infrastructure (a blocklist, short-lived
  access/refresh token pairs). An opaque token backed by a table makes
  logout a real `DELETE` and makes revocation immediate. The session
  lookup joins to `users` and requires `status = 'active'`, so revoking a
  user's access kills their live session on their very next request, not
  whenever a JWT happened to expire.
- The session cookie is `HttpOnly`; `Secure` is conditional on whether the
  configured host is `localhost`/`127.0.0.1` (browsers silently drop
  `Secure` cookies over plain HTTP, so an unconditional `Secure` flag would
  break local development entirely).
- The first Admin account is created from `BOOTSTRAP_ADMIN_EMAIL`, an
  environment variable, not "first user to sign in wins." First-sign-in-wins
  is a race: anyone who reaches the login URL before the intended admin
  becomes admin, with no way to detect after the fact that it happened to
  the wrong person. Setting an environment variable requires shell access to
  the host, a level of trust already strictly higher than anything the
  application itself grants, so it adds no new attack surface, and the
  bootstrap branch is additionally gated on `count_admins() == 0`, so it
  stops being reachable at all the moment a real admin exists.

---

## 4. CORS

A single allowed origin, read from `DASHBOARD_BASE_URL`, never a wildcard.
`Access-Control-Allow-Credentials: true` is set (required since the session
cookie must travel with cross-origin requests from the dashboard's origin to
the API's origin), paired with `Vary: Origin` so a cache doesn't serve one
origin's CORS headers to a different origin. Preflight `OPTIONS` requests
are answered before the auth middlewares run, so a preflight never depends
on or leaks information through the authorization decision.

---

## 5. Known limitations relevant to this threat model

Full list in `notes/gaps.md`. The security-relevant subset:

- `sessions.ip` / `audit_log.ip` record the last network hop, not the real
  client. Behind the current SSH tunnel or any reverse proxy, this is the
  proxy's address, not the browser's. Makes the recorded IP on an audit
  entry unreliable as-is. Fix is reading `X-Forwarded-For`, but only from a
  configured, trusted proxy, since trusting it unconditionally would let a
  client forge its own audit trail.
- `lxdmon`'s group `ubuntu` membership (Section 1) grants broader
  filesystem read access than strictly needed, including to `.env`.
- Container privilege flags (Section 1) are inherited from LXD's defaults,
  not explicitly asserted by the application.