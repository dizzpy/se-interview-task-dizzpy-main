# Final Report, Hobby Server Monitor

## Time Spent

Rough breakdown across roughly four days of work, not a timesheet.

| Area | Time |
| --- | --- |
| Environment setup (Multipass VM, LXD, Google OAuth) | ~3h |
| Backend, auth, DB schema, migrations | ~5h |
| Backend, LXD client, container CRUD, host capacity | ~5h |
| Backend, collector, TinyFlux, retention | ~5h |
| Backend, users, quota, terminal | ~5h |
| Dashboard (Astro, vanilla TS islands, all pages) | ~6h |
| Testing (unit, integration, live verification against real LXD) | ~4h |
| Deployment (systemd, hardening, real reboot test) | ~2h |
| Debugging production-only bugs (see below) | ~3h |
| Documentation and report | ~2h |
| **Total** | **~40h** |

## Key Decisions

More than three of the brief's open questions, answered with the actual
reasoning, not just the choice.

### Where does an authorization decision get made, and how do you stop an endpoint written next month from missing it?

Authorization lives in one place: `AuthzMiddleware`, which runs after a
separate `AuthnMiddleware` has resolved who is asking. Every Falcon
resource class must declare an `auth` attribute: `PUBLIC`, a role set via
`requires_roles(...)`, or a per-method map via `per_method(...)` for routes
where different HTTP verbs need different roles. For example, `GET
/containers` is open to both roles while `POST /containers` is admin only.
A resource with no declaration at all raises 500, not a silent
pass-through. The failure mode for "forgot to think about auth" is loud,
not invisible.

The part that actually answers "next month": `test_authz_coverage.py`
walks every registered route in the compiled Falcon router and asserts
each one declares `auth`. A route added later that skips this fails the
test suite, not just a code review someone might miss. I considered and
rejected a decorator on each responder instead, since that fails open: an
endpoint written without the decorator is simply unprotected, and nothing
detects it. The middleware plus coverage test approach fails closed at two
separate layers instead.

### `pylxd` needs privileged access to LXD. What does that access grant, and what did you do about it?

Covered in full in `docs/threat-model.md`. Short version: LXD socket
access is effectively root-equivalent on the host, since a privileged
container can mount the host filesystem. Mitigation: a dedicated
unprivileged system user (`lxdmon`, no shell, no home) under systemd with
`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`, and
`ReadWritePaths` scoped to only the data directory. Verified working, not
assumed: `/host/capacity` returns live data and the collector writes
successfully under this hardening.

Two layers of this were tightened during a final review pass before
submission. First, containers are now created with `security.privileged`
and `security.nesting` explicitly set to `false`, rather than relying on
LXD's own defaults for those flags. An earlier version left this implicit,
which was caught by grepping the actual create config and finding neither
flag was set anywhere. The fix was verified against a live daemon: `lxc
config get <name> security.privileged` shows `false` explicitly on a
container created after the fix, versus unset on one created before it.
Second, the honestly documented residual risk that remains: `lxdmon`'s
membership in group `ubuntu` (needed to traverse `/home/ubuntu` where the
code lives) is broader than ideal, since it grants read access to
everything group-readable there, including `.env`. The correct fix is
deploying outside `/home` entirely, not done here, documented instead.

### What is in your metric store after a month of uptime?

Raw points are polled every 10 seconds and written to TinyFlux. An hourly
retention pass compacts anything older than 24 hours into 5-minute
averages. State and limit fields carry the last value instead of
averaging, since averaging a state code would produce a state that does
not exist. Points older than 30 days are dropped. Measured directly, not
estimated: one full retention pass on roughly 52,000 points took 145.7
seconds, because TinyFlux implements a delete as a full-file rewrite, so
cost tracks file size, not the number of points removed.

That measurement is what surfaced a real problem. Running that inline in
the poll loop would have been a 2.5-minute collection gap every hour, well
past the dashboard's 30-second staleness threshold. The fix: retention
runs on a background thread holding a lock on the TinyFlux handle. A poll
tick that finds the lock held queues its points in memory instead of
blocking, then flushes them once the pass completes, with their original
timestamps preserved.

### How real is your terminal, and what can an authenticated user do with it that you did not intend?

Argv-only execution via `shlex.split()`, never a shell string, never
`shell=True`. An explicit allowlist of binaries, checked after an outright
rejection of shell metacharacters. Execution as an unprivileged uid inside
the container. A hard timeout enforced inside the container (`timeout -k 1
5 <argv>`, not just an outer `asyncio.wait_for`, since the outer-only
version would return control to the caller while leaving the process
running and a worker thread blocked). Output capped at 64KB. Rate limited
to 10 commands per minute per user. Every call audited.

Verified directly against a live LXD daemon: watching `lxc monitor
--type=operation` while sending rejected commands confirmed they generate
zero LXD operations. This means the allowlist gate sits before the LXD
call, not merely filtering its result after the fact.

### Sessions versus JWT

Opaque random tokens in a SQLite table, not JWTs. Logout is a real
`DELETE`. Revoking a user's status invalidates their live session on the
very next request, since the session lookup joins to `users` and requires
`status = 'active'`. A bare JWT cannot do this without extra
infrastructure like a blocklist.

### How does the first Admin come to exist, and why can that mechanism not be abused?

`BOOTSTRAP_ADMIN_EMAIL`, an environment variable, not "first user to sign
in wins." The latter is a race that anyone reaching the login URL first
can win, with no way to detect afterward that it happened to the wrong
person. Setting an environment variable requires host shell access,
already a higher trust level than the app grants anyone. The bootstrap
path is additionally gated on `count_admins() == 0`, so it stops being
reachable the instant a real admin exists.

### What exactly does a quota measure, and what happens at the moment someone reaches it?

Quota measures allocated, not used: the sum of `ram_mb`, `cpu_cores`, and
`disk_gb` across a user's non-deleted containers. The check and the write
share a single `BEGIN IMMEDIATE` SQLite transaction so two concurrent
create requests near the boundary cannot both pass. This was verified with
a deliberately broken version using `BEGIN DEFERRED`, which does deadlock
on the read-then-write lock upgrade rather than letting both through,
confirming the test genuinely catches a bad implementation rather than
passing by construction.

The LXD call itself happens outside the transaction, since holding a
database write lock across a roughly 60-second container create would
block every other writer. Instead: a cheap pre-check, then LXD, then the
transaction re-checks and either commits or deletes the just-created
instance if the re-check loses the race. Admins are quota-exempt, since
metering them would leave a fresh-install bootstrap admin, quota zero by
schema default, unable to create anything at all. An admin can create on
behalf of another user via an optional `owner_user_id`, with the quota
charged to that owner, not the admin.

## Issues Encountered and Solutions

Three real bugs, in the order they were found, including what did not
work the first time.

### 1. LXD's `wait=True` and a false 503

Early container-create testing returned 503 while LXD had actually
finished building the container successfully in the background. Cause: a
short read timeout on the connection that `instances.create(wait=True)`
holds open server-side for the full duration of the create, which can take
up to a minute. The fix split the timeout into a short connect timeout,
5 seconds, fail fast if LXD is not reachable at all, and a long read
timeout, roughly 180 seconds, since a create is allowed to actually take
that long. This also surfaced a rollback gap: the original code's failure
path only fired on a DB write failure, not on a client-side timeout, which
could leave an orphan container that LXD knew about and SQLite did not.

### 2. The collector and create race on `lxd_uuid`

Worked completely fine in every development test, because the collector
was only ever run by hand for short bursts. The moment both the API and
the collector ran continuously under systemd, the actual deployed
condition, every single container creation started failing with
`sqlite3.IntegrityError: UNIQUE constraint failed: containers.lxd_uuid`.
An LXD create takes up to roughly 60 seconds. The collector polls every 10
seconds, so it would see the half-built instance mid-create and adopt it
as an ownerless row before the API's own insert ran. The API's insert then
collided with the row the collector had already created, failed, and its
compensating rollback deleted the instance it had just built.

This is a textbook example of a bug invisible until the system runs the
way it is actually meant to run. The fix: the create path now does `ON
CONFLICT(lxd_uuid) DO UPDATE`, claiming the collector's ownerless adopted
row instead of colliding with it. Verified by reverting the fix and
confirming the exact same `IntegrityError` returns, then restoring it and
confirming a real create against live LXD succeeds with the correct owner.

### 3. The TinyFlux permission bug, six hours of silent data loss

The most serious issue found, and the best evidence that live, sustained
verification matters more than any amount of unit testing. Under
continuous systemd operation, the collector ran cleanly for about 14
hours, then began failing on every single subsequent tick, roughly 2,171
times over the following 6 hours, with `ValueError: I/O operation on
closed file` inside TinyFlux's write path. The service itself never
crashed, since systemd's `Restart=on-failure` combined with the
collector's own retry-loop design kept it alive, which is exactly why the
failure went unnoticed. The `metrics_latest` snapshot table is updated
before points are flushed to TinyFlux, so the dashboard kept showing live,
non-stale metrics the entire time. Only history silently stopped
accumulating.

Root cause, traced through several layers: `deploy/install.sh` had made
the data directory group-writable but left the files themselves owned by
`ubuntu`, while the service runs as `lxdmon`. Group write permission is
enough for SQLite and for appending to TinyFlux, so this looked completely
fine for the first 14 hours. TinyFlux implements a delete differently,
though, as `shutil.copy(temp, original)`, and `shutil.copy` is `copyfile`
followed by `copymode`, and `copymode` is a `chmod`. Only a file's owner
may `chmod` it. The file-swap function closes the primary handle before
the copy and reopens it after, with no `try`/`finally`, so when the
`chmod` raised `PermissionError`, the reopen never ran, and every write
after that point hit a closed handle. It only became terminal, rather than
self-healing, because a delete also invalidates TinyFlux's internal index.
A closed handle with a still-valid index recovers on its own, but a closed
handle and an invalidated index does not, confirmed by testing both states
directly.

The trigger timing, first failure at almost exactly the 14-hour mark, was
not the hourly retention interval itself, since passes were running hourly
the whole time and correctly finding nothing old enough to compact. It was
the 24-hour raw-data age threshold: the first retention pass to find any
raw data actually old enough to delete was the first one to exercise the
failing code path at all.

Fixed at both ends: `deploy/install.sh` now `chown`s the data files to the
service user so the `chmod` inside TinyFlux's swap is one the process is
actually allowed to make, and the collector no longer trusts a long-lived
TinyFlux handle across the retention thread. A single accessor method
checks the handle's validity before every use, and a failed pass discards
and recreates the instance rather than continuing to hand out a dead one.
As defense in depth beyond the root-cause fix, a write that still hits
this specific error now retries once against a freshly reopened instance,
requeuing the points on failure, bounded, dropping the oldest if the queue
grows unbounded, rather than silently losing them. Live-verified over a
real 26-minute window with retention temporarily set to fire every 120
seconds and 400 aged points seeded to force real deletes: 13 checkpoints,
zero closed-file errors, zero failed retention passes, file size growing
monotonically throughout.

A second, related bug surfaced once ownership was fixed and the swap
started succeeding: the temporary file's restrictive `0600` permission
mode was carried onto the live metrics file by the copy, silently locking
the group back out of a file the service itself owned. Fixed with an
explicit mode restore in a `finally` block after every retention pass.
Tests alone would not have found this. It only appeared when the real pass
ran as the real service user against the real file.

## What I Learned

The single biggest lesson: a bug's absence in testing is not evidence of
its absence in production, if the testing never runs the system the way
production actually runs it. The collector was tested extensively, unit
tests, mocked LXD, short manual runs, and every one of those passed. The
bug only existed at the intersection of "the collector runs continuously
for many hours" and "the process user genuinely does not own the files it
is writing to," neither of which any development session had actually
recreated. The fix was not better tests in the abstract, it was running
the real deployed system for real hours and reading `journalctl` rather
than trusting a green test suite.

Also learned concretely: LXD's `wait=True` semantics and why a short read
timeout on a long-running operation produces a false failure. That
TinyFlux's delete is a full-file rewrite rather than an in-place
operation, with real cost and real permission implications that follow
from that design. And that systemd's `Restart=on-failure` combined with a
survivable-error design in application code can keep a broken service
looking healthy from the outside while it silently does nothing useful,
which is its own lesson about what "the service is running" actually
proves and does not prove.

## Bonus Features Implemented

- GitHub Actions CI (backend tests, dashboard typecheck and build).
- Hardened systemd units beyond minimum (`NoNewPrivileges`,
  `ProtectSystem=strict`, `ProtectHome=read-only`, `PrivateTmp`,
  `RestrictSUIDSGID`), verified through a real reboot rather than assumed.
- `test_authz_coverage.py` meta-tests that prove the fail-closed guard
  rail actually fires against six distinct malformed resource shapes, not
  just that it stays quiet on correct ones.
- Configurable retention interval (`COLLECTOR_RETENTION_INTERVAL_SECONDS`)
  specifically to make a real retention pass observable without waiting an
  hour, used directly to force and verify the fix for the TinyFlux bug.
- Owner-on-behalf-of container creation, so an admin can provision for a
  user with quota correctly charged to that user.
- Explicit `security.privileged` and `security.nesting` assertion at
  container create time, closing a gap where the app previously relied on
  LXD's own defaults rather than guaranteeing the property itself.

## Resource Measurements

Method: `ps -o pid,rss,%cpu,cmd` against both service PIDs, two samples 15
minutes apart, idle, no browser attached, 4 containers being polled every
10 seconds, both services running under systemd.

| Metric | Start | +15 min |
| --- | --- | --- |
| `uvicorn` (API) RSS | 44,684 KB | 44,684 KB, no growth |
| `collector` RSS | 37,592 KB | 39,448 KB, plus 1,856 KB |
| API %CPU (lifetime avg) | 0.8% | 0.5% |
| Collector %CPU (lifetime avg) | 0.7% | 0.6% |
| `metrics.tinyflux` size | 182,606 B | 295,176 B |
| `app.db` size | 65,536 B | 65,536 B, writes absorbed by WAL |

Derived: TinyFlux grew roughly 123 bytes per second at 4 containers polled
every 10 seconds, about 10.6 MB per day before retention compaction.
Separately measured on a 3-container run: roughly 283 bytes per point,
steady-state ceiling of about 14 MiB after retention reaches equilibrium
(raw data up to 24 hours plus 5-minute buckets up to 30 days), roughly 4.7
MiB per container.

The collector's 1.8 MB growth over 15 minutes is reported honestly rather
than claimed as flat. It is plausibly allocator arena growth rather than a
real leak, but this was not confirmed over a longer window, and is listed
as an open item below rather than asserted either way.

## Known Limitations

Directly from `notes/gaps.md`:

- `sessions.ip` and `audit_log.ip` record the last network hop, the tunnel
  or a reverse proxy, not the real browser client. Fix requires reading
  `X-Forwarded-For` from a configured, trusted proxy list. Unconditional
  trust would let a client forge its own audit trail.
- TinyFlux's file rewrite is non-atomic. A read from the API process
  during a retention pass in the collector process can theoretically hit
  a torn file. The lock added to prevent this is in-process only and
  cannot span processes. The read path retries twice with a short delay
  and degrades to an empty series rather than a 500 if it still fails.
- The exec rate limiter, 10 per minute per user, is per-process, in-memory
  state. Correct for the current single-worker deployment (`--workers 1`,
  chosen specifically for this reason), but would silently multiply under
  multiple workers.
- The 64KB terminal output cap protects the HTTP response, not server
  memory. `pylxd` buffers full command output before this application can
  truncate it.
- `lxdmon`'s group `ubuntu` membership, needed to traverse `/home/ubuntu`
  where the code is deployed, grants broader filesystem read access than
  ideal, including to `.env`. The real fix is deploying outside `/home`.
- The write-retry logic added for the TinyFlux bug can write the same
  batch of points twice if the first attempt partially succeeded before
  failing. This is deliberate, since duplicate points average out
  identically within a 5-minute bucket, whereas a dropped point is
  unrecoverable.
- A failed retention pass leaks one temporary file, bounded in practice by
  `PrivateTmp=yes` clearing it on service restart, but not cleaned up
  proactively.
- `metrics_latest` retains a `stale=1` row for a soft-deleted container
  rather than removing it, consistent with the general soft-delete policy
  but not explicitly pruned.
- Running the collector by hand as the `ubuntu` user, rather than through
  systemd as `lxdmon`, cannot complete a retention pass, the mirror image
  of the bug above. It now degrades gracefully, the pass fails, the handle
  is discarded, polling continues, rather than corrupting anything, but
  retention is effectively production-only unless ownership is manually
  adjusted for local testing.

## AI Tool Usage

Claude Code was used for the substantial majority of implementation across
every part of the system, working from detailed written specifications
for each feature area: auth, database schema, LXD integration, the
collector, quota enforcement, the terminal, the dashboard, deployment.
Claude, in chat, was used for planning, sprint sequencing, and writing
this documentation from information gathered directly out of the actual
codebase and test and deployment output rather than from memory of the
conversation.

What was accepted as-is: the large majority of implementation across all
sprints, after review.

What was corrected or rejected, specifically:

- A real authorization bug. Container create, update, and delete were
  initially implemented as reachable by both `admin` and `user` roles. The
  brief is explicit that only Admin may create, update, or delete
  containers. This was caught during review, not by any test, and fixed
  by moving to per-method role declarations, `GET` open to both roles,
  `POST`/`PATCH`/`DELETE` admin only, with the dashboard updated to match
  by hiding the relevant controls entirely for non-admin users rather than
  merely disabling them.
- Unused fields left over from an earlier design. Quota-related fields
  were added to `/auth/me` to support a create-form design that was then
  changed to read owner quota from `/users` instead. The unused fields and
  their test were explicitly reverted rather than left as dead code, to
  keep the diff and the API surface honest.
- A test that passed for the wrong reason. The first attempt at
  reproducing the TinyFlux closed-handle bug passed against the unfixed
  code, because closing a handle alone is auto-recovered by TinyFlux. The
  actual failing state required a closed handle combined with an
  invalidated index. The invalid test was identified and replaced before
  being trusted.
- A silently missing security assertion. Container creation set resource
  limits but never explicitly asserted `security.privileged` or
  `security.nesting`, relying on LXD's own defaults instead. Found by
  grepping the actual create config during a final review pass rather than
  assuming it was covered, and closed with an explicit fix plus a test
  that checks the values are serialized as strings, not booleans, since
  LXD rejects the latter.

Verification was treated as separate from "tests pass" throughout. For
each of the real bugs described above, the practice consistently applied
was: revert the fix and confirm the original failure reproduces exactly,
then restore the fix and confirm it is resolved, rather than accepting a
passing test suite alone as proof. The most significant instance of this
was the TinyFlux fix, verified with a real 26-minute live monitoring
window against the actual running systemd service with synthetic aged
data seeded specifically to force real retention deletes, not merely a
unit test in isolation.

The actual bar throughout was not "did the tests pass" but "do I
understand why this is correct and what it would look like if it were
not." That is the standard I should be able to meet for any line in this
submission if asked.