# Decisions

## DB schema — initial pass (001_init.sql)

- **Sessions are opaque tokens in a table, not JWTs.** A JWT can't be revoked
  before its expiry without extra infrastructure (a blocklist, short TTLs plus
  refresh tokens, etc). With `sessions` as a table, logout is a `DELETE`, and
  it's real: the token stops working on the next request, not whenever it
  happens to expire.

- **Containers are keyed on `lxd_uuid`, not `lxd_name`.** LXD container names
  can be renamed after creation; a UUID doesn't change. Keying the row on
  UUID means a rename in LXD doesn't orphan `container_access` grants or
  metrics history tied to the old name.

- **Containers use soft delete (`deleted_at`), not a hard `DELETE`.** A
  container can be deleted in LXD while still referenced by
  `container_access` rows and (once wired up) TinyFlux history keyed on its
  id. Soft-deleting keeps those joins intact and keeps the audit trail and
  historical charts meaningful after the container is gone, instead of
  cascading deletes or leaving dangling foreign keys.

- **No ORM.** CLAUDE.md constraint: stdlib `sqlite3`, parameterised queries
  written by hand. Every query is a plain string a reviewer can read and
  reason about without knowing an ORM's query-generation behavior — every
  line is directly defensible.

- **`schema_migrations` bug, fixed.** `migrate.py` creates `schema_migrations`
  defensively (`CREATE TABLE IF NOT EXISTS`) before it checks which versions
  are already applied — it has to exist before that query can run. `001_init.sql`
  also defined `schema_migrations`, so the second run (and the migration
  bookkeeping in general) hit `table schema_migrations already exists`.
  A migration file must never define that table itself; it belongs solely to
  the runner. Removed the `CREATE TABLE schema_migrations` block from
  `001_init.sql`.

## Auth — Google OAuth, sessions, authorization

(Sessions vs JWT is covered above and not repeated here.)

- **The first admin comes from `BOOTSTRAP_ADMIN_EMAIL`, not "first sign-in
  wins".** First-sign-in-wins is a race: between deploy and the real admin
  signing in, anyone who reaches the login URL becomes admin, and there is no
  way to tell afterwards that it happened to the wrong person. Setting an env
  var requires shell access to the host — a level of trust already strictly
  higher than anything the app itself grants, so it adds no new attack
  surface. The bootstrap branch is additionally gated on `count_admins() == 0`,
  so it stops being reachable the moment an admin exists; re-running it later
  is a no-op rather than a second back door.

- **Authorization lives in fail-closed middleware, not in the resources.**
  `AuthnMiddleware` only resolves *who is asking* (session cookie → user row,
  or `None`) and never rejects. `AuthzMiddleware` runs after it and makes the
  decision. Every resource must declare an `auth` attribute: `PUBLIC` for
  deliberately open routes, or `requires_roles(...)` for everything else. A
  resource with no declaration raises 500, not a pass-through — forgetting the
  declaration takes the endpoint down loudly instead of silently exposing it.
  `PUBLIC` is a distinct sentinel object rather than `None`, so the most likely
  way to *forget* (`auth = None`) still fails closed.
  `tests/test_authz_coverage.py` walks the router's registered resources and
  asserts every one declares `auth`, so a route added next month that skips the
  check fails CI rather than shipping. The alternative — a decorator on each
  responder — was rejected because it fails open: an endpoint written without
  the decorator is simply unprotected, and nothing detects it.

- **Invite-only means an uninvited sign-in creates no row at all.** The
  callback resolves an existing user by email; if there is no row, or its
  status is not `invited`/`active`, it redirects to a "not invited" page and
  sets no session. It does not create a disabled/pending row. Auto-creating
  even a disabled row would let any Google account on the internet write to
  the users table, which is both an unbounded-growth problem and a way to
  probe/pollute the invite list. Admin invite is the only path that creates a
  user.

- **Sign-in requires a Google-verified email.** The whole invite model keys on
  the email address, so an unverified address would let someone claim an
  invite for an address they do not own. The callback rejects
  `email_verified == false`.

- **Revoking a user kills their live sessions immediately.** `get_session_user`
  joins to `users` and requires `status = 'active'`, so revocation takes effect
  on the very next request rather than leaving an existing cookie usable until
  its 7-day expiry.

- **Dev runs behind an ssh tunnel because Google will not redirect to a private
  IP.** The app runs in a multipass VM (`192.168.252.2`); the browser is on the
  host mac. Google only accepts `http://` redirect URIs on `localhost` or
  `127.0.0.1`, so the VM's IP cannot be registered, and VS Code's port
  forwarding accepted connections without carrying them. Fix is an explicit
  tunnel from the mac, kept open while developing:

      ssh -N -L 9000:127.0.0.1:8000 -L 9001:127.0.0.1:4321 ubuntu@192.168.252.2

  `GOOGLE_OAUTH_REDIRECT_URI` and `DASHBOARD_BASE_URL` therefore point at the
  tunnel ports (9000/9001), not the ports the servers bind inside the VM
  (8000/4321) — the values only have to match what the *browser* reaches, which
  is all Google validates. The console's authorized redirect URI must match
  `GOOGLE_OAUTH_REDIRECT_URI` exactly. A production deployment on a real host
  with a domain and TLS would not need any of this.

## Background collector and the time-series store

- **The collector is a separate process, not a thread inside the API.** Run as
  `python -m collector`, supervised by `deploy/monitor-collector.service`. A
  thread inside uvicorn would stop collecting whenever the API was restarted or
  reloaded, would collect N times over if the API were ever run with multiple
  workers, and would make "the metrics collector runs independently of the UI"
  untrue. As two processes, either can be restarted without interrupting the
  other, and the API keeps serving the last known snapshot from SQLite while the
  collector is down. They communicate only through `app.db` and the
  `.tinyflux` file.

- **`cpu_pct` is derived by the collector, not reported by LXD.** LXD exposes
  `state.cpu.usage`, a cumulative nanosecond counter — a percentage does not
  exist in a single sample. The collector keeps the previous counter per
  container in memory and computes
  `delta_ns / (elapsed_seconds * 1e9 * cores)`. The first sample after start-up
  therefore reads 0, and a container restart (which resets the counter, giving a
  negative delta) also reads 0 rather than a spike. The denominator is the
  container's own `limits.cpu` where one is set, so 100% means "using everything
  it was allocated", and falls back to the host core count read from LXD when the
  container is unlimited.

- **Reconciliation is keyed on `lxd_uuid`, which is what makes rename and delete
  survivable.** Every tick compares what LXD reports against the `containers`
  table. A row whose `lxd_name` no longer matches is `UPDATE`d in place and an
  audit row (`container.renamed`, null actor) is written — the row id, its
  `container_access` grants and its collected history all stay attached, because
  none of them were ever keyed on the name. A row whose UUID stops appearing in
  LXD gets `deleted_at` set, never a hard `DELETE`, so the history and the audit
  trail still resolve afterwards.

- **An instance created outside the app is adopted, not ignored.** `lxc launch`
  on the host produces an instance this app has no row for. Ignoring it would
  mean the dashboard silently disagrees with `lxc list`, and `metrics_latest`
  cannot hold a row for it anyway because it is keyed on `containers.id`. The
  collector inserts a row with `owner_user_id = NULL` and audits
  `container.adopted`. Unowned means only admins see it (the non-admin visibility
  query matches on owner or an explicit grant, and NULL matches neither) and it
  counts against nobody's quota until an admin assigns it.

- **A soft-deleted row is never written to again.** If a row already has
  `deleted_at` set, the collector skips it entirely rather than resurrecting it.
  A delete is a human decision and the collector does not undo it.

- **LXD being down flags the data as stale instead of blanking it.** Any typed
  failure from `lxd_client` marks every `metrics_latest` row `stale = 1`, logs,
  and returns — the last known values stay visible with a stale marker rather
  than the dashboard flickering to zero. Crucially the reconcile step is skipped
  too: an unreachable daemon reports no instances, and treating that as "every
  container vanished" would soft-delete the entire fleet. The next successful
  tick clears the flag by upserting with `stale = 0`. Verified by stopping the
  daemon (`sudo snap stop lxd`) under a running collector.

- **Retention: raw for 24h, 5-minute averages for 30 days.** At the 10s poll
  interval, 3 containers produce 25,920 raw points a day. Compaction turns each
  container's 8,640 daily points into 288, a 30:1 reduction, and points past
  `METRICS_RETENTION_DAYS` are dropped. Measured on this host at ~283 bytes per
  point:

  | | points | size |
  |---|---|---|
  | 30d of 5m summaries, 3 containers | 25,920 | 7.00 MiB |
  | 24h of raw, 3 containers | 25,920 | 7.02 MiB |
  | **steady-state ceiling** | **51,840** | **14.02 MiB** |

  Uncompacted, the same month would be ~210 MiB and growing without bound. The
  ceiling is roughly 4.7 MiB per container, so the "low tens of MB" claim holds
  to about 6 containers on this box before it is worth revisiting.

  Averaging is applied per 5-minute bucket to the measured fields only.
  `state_code`, `mem_limit_mb` and `disk_limit_mb` are configured levels rather
  than measurements — averaging a state code across a stop would report 102.5, a
  state that does not exist — so those carry the last value in the bucket.

- **The retention pass runs on its own thread and the poll loop queues points
  behind it.** Measured on the steady-state file above, one full pass takes
  **145.7s** — TinyFlux is a CSV store and a delete rewrites the entire file, so
  the cost tracks total file size rather than the number of points removed.
  Running that inline in the poll loop would stop collection for two and a half
  minutes every hour, which is long enough for `metrics_latest` to cross its 30s
  staleness threshold and for the dashboard to blank once an hour. Instead the
  pass takes a lock on the TinyFlux handle in a worker thread; a tick that finds
  the lock held appends its points to an in-memory queue and carries on writing
  to SQLite, so the snapshot table never goes stale and the queued points land,
  with their original timestamps, on the first tick after the pass finishes.
  Nothing is dropped and nothing is written twice.

- **Compaction writes the summaries before it deletes the raw points.** The two
  steps are not atomic in TinyFlux, so one of them has to be the risk. Writing
  first means an interrupted run leaves duplicated data rather than a hole, and
  the next run skips any bucket that already has a summary, so the duplicate
  never materialises.

## Users, quotas and access grants

- **Quota measures *allocated*, not *used*.** A user's total is the sum of
  `ram_mb`, `cpu_cores` and `disk_gb` across their non-deleted containers,
  whatever those containers are currently doing. Metering live consumption
  instead would mean a user could create ten idle containers that each pass the
  check and then all start at once, oversubscribing the host with nothing to
  point at as the moment it went wrong. Allocation is also the number the host
  actually reserves: LXD holds the root disk and the memory limit whether the
  instance is running or stopped. The consequence to be honest about is that
  stopping a container frees nothing from a user's budget — deleting it is the
  only way to get the allocation back. `tests/test_quota.py` states that
  explicitly so the behaviour is a decision and not an accident.

- **The quota check and the write are one `BEGIN IMMEDIATE` transaction.** A
  deferred transaction begins on the first *write*, so the `SELECT SUM(...)` that
  computes the current allocation would run outside it and two requests arriving
  together would both read the same pre-insert totals and both pass. `BEGIN
  IMMEDIATE` takes the write lock before that SELECT, which serialises the pair.
  `PRAGMA busy_timeout=5000` makes the loser wait for the lock rather than fail.
  This is worth being precise about: with `BEGIN DEFERRED` the race does not
  merely let both through, it *deadlocks* — both hold a read lock, both try to
  upgrade to a write lock, and `busy_timeout` cannot resolve it because neither
  can proceed. Swapping the keyword and re-running
  `test_two_concurrent_creates_that_together_exceed_quota_leave_exactly_one_winner`
  reproduces `database is locked` on demand.

- **The transaction never spans the LXD call.** The check runs twice: a cheap
  pre-check before touching LXD so a hopeless request never creates a container
  it is about to destroy, and the binding one inside the transaction. Holding the
  SQLite write lock across `instances.create(wait=True)` would block every other
  writer for the length of a create — up to the 180s read timeout — which is a far
  worse failure than the rare wasted create the two-phase approach costs. When
  the in-transaction check is the one that fails, the instance LXD just made is
  deleted before the 409 is returned, reusing the compensating delete that was
  already there for a failed row write.

- **Create writes LXD first, a limit change writes SQLite first.** The asymmetry
  is deliberate and has one cause: the `containers` row is keyed on `lxd_uuid`,
  which does not exist until LXD has created the instance, so the insert *cannot*
  come first. A limit change has no such constraint, so it takes the safer order
  — the row moves inside the transaction and LXD is updated after, because
  reverting a SQLite `UPDATE` is reliable whereas reverting LXD requires LXD to
  still be reachable, which is exactly what is in doubt when the call just failed.

- **Admins are not metered.** An admin can set their own quota to any value with
  a single `PATCH /users/{id}`, so enforcing a quota against them is a step, not
  a protection. Metering them instead has a concrete cost: every quota column
  defaults to 0, so the bootstrap admin would be unable to create anything on a
  fresh install until they patched themselves, which is a confusing first
  experience for no security gain. Admins are still bound by `container_spec`'s
  validation against real host capacity, so "unmetered" is not "unbounded".
  `GET /usage` reports `quota_enforced: false` for them rather than showing a
  zero quota next to a non-zero allocation and looking broken.

- **A limit change is charged to the container's owner, not to the caller.** An
  admin resizing someone else's container spends that user's budget. Charging the
  admin (or nobody, via the exemption) would let a user's total quietly exceed
  their quota with no record of how. A container adopted from outside the app has
  `owner_user_id = NULL` and therefore no budget to charge, so its limits can be
  changed freely — consistent with it counting against nobody in the collector's
  adoption rule.

- **The container being resized drops out of its own owner's total.** Otherwise
  the current allocation would be counted twice and every raise, including a
  *reduction*, would look over budget.

- **Quota `0` means "may allocate nothing", not "unlimited".** The schema default
  is 0, so the fail-closed reading is the only safe one: an invited user with no
  explicit quota can create nothing until an admin gives them a budget. The test
  helper `make_user` therefore has to pass an explicit quota, which is a small
  cost for a default that cannot silently grant the whole host.

- **The last active admin cannot be demoted or revoked.** Both operations are
  self-inflicted lockouts with no in-app recovery — the bootstrap branch is gated
  on `count_admins() == 0`, and a revoked admin still counts as an admin for that
  check, so there would be no way back without shell access to the database. The
  guard is a 409 rather than a silent no-op so the caller knows the change did not
  apply.

- **Granting the same access twice is idempotent, not a conflict.** `INSERT OR
  IGNORE` plus a `granted` flag in the response: an admin clicking the button
  twice is not an error, but the response still distinguishes "created" (201)
  from "already there" (200) rather than pretending work happened.

- **`GET /usage` 503s when LXD is down rather than degrading.** Its whole purpose
  is allocated-versus-available, and "available" has no honest value without the
  live host capacity. Returning the allocation half alone would render a page
  whose denominators are missing or stale without saying so. This matches
  `GET /host/capacity`; the endpoints that must survive LXD being down —
  `/metrics/latest` and the container list — are the ones that read only SQLite.

- **Per-container consumption is one TinyFlux scan for the whole fleet.**
  `summarise_all` runs a single query filtered on resolution and time window and
  buckets the points by their `cid` tag in Python. TinyFlux is a CSV store, so a
  per-container search would re-scan the entire file once per container. Network
  counters are cumulative, so consumption over the window is last-minus-first
  clamped at zero, not a sum — a counter reset reads as 0 rather than as a
  spike, the same rule the collector uses for `cpu_pct`.

## Terminal

- **The policy rejects the raw string before it parses it.** The metacharacter
  scan (`; | & $ ` > <` and newlines) runs on the input as received, ahead of
  `shlex.split`. Order matters: a string with unbalanced quotes makes
  `shlex.split` raise, and if parsing came first the error path would be reasoning
  about a half-parsed command. Scanning first means the answer to `rm -rf / ; echo
  ok` is decided by the `;` alone, whatever follows it.
  `test_rm_rf_is_rejected_before_shlex_ever_runs` monkeypatches `parse` to raise
  if it is reached, so the ordering is asserted rather than assumed.

- **Allowlist, not denylist.** Thirteen read-only commands, matched on `argv[0]`
  after parsing. A denylist of dangerous binaries is unbounded — it has to
  anticipate every name of every tool present in every image — while an allowlist
  is wrong only in the direction of refusing something harmless, which a user can
  report. A rejection names the command and lists what is permitted rather than
  dropping it silently.

- **There is no shell anywhere in the path.** `instance.execute()` takes an argv
  *list*, so the metacharacter check is defence in depth rather than the actual
  barrier: even if a `;` got through, it would arrive as a literal argument to
  `ls`, not as a command separator. The exec resource resolves the instance by
  **database id** and reads `lxd_name` from that row, so no client-supplied name
  string ever reaches pylxd.

- **The 5s timeout is enforced inside the container, not just on our side.** The
  argv is wrapped as `timeout -k 1 5 <argv>`. Wrapping the call in
  `asyncio.wait_for` alone would return a timeout to the caller while leaving the
  process running in the container and the worker thread blocked on it — the
  request would look handled and the resource leak would be invisible. `timeout`
  actually kills it: verified against a real container with `free -s 1`, which
  returned exit code 124 after 5.2s with its partial output intact and no orphan
  process left behind. `asyncio.wait_for` is still there at 10s as a backstop for
  LXD itself hanging, a case the container-side wrapper cannot cover.

- **Exec runs as uid/gid 1000, never root.** Nothing on the allowlist needs root,
  and a read-only command running as root can still read files an unprivileged
  user should not — `cat /etc/shadow` is on the allowlist as far as `cat` is
  concerned. Verified with `id`: `uid=1000(ubuntu)`.

- **Rate limiting is an in-memory rolling window, not a table.** Ten calls per
  minute per user. A rolling window rather than fixed buckets, so ten calls at
  0:59 cannot be followed by ten more at 1:01. An exec budget is per-process
  runtime state with no value after a restart, so a `sqlite` table would buy
  durability nobody needs and add a write to every call. The limit is checked
  before the policy runs, so a caller cannot probe the allowlist for free.

- **Rejected commands are audited too.** `container.exec.rejected` records the
  attempted string and the reason. An accepted exec records the argv list and the
  exit code. Someone probing for a way out of the allowlist is exactly what the
  audit trail should show, and it is the only place that attempt is visible at
  all, since by design nothing reached LXD.

## Continuous operation — what only a long-running deployment showed

Everything below came out of running the collector under systemd for a day. None
of it was reachable in development, where the collector was only ever started by
hand for a few minutes at a time.

- **The collector stopped writing for six hours and nothing said so.** At
  11:50:37 a retention pass raised `PermissionError: Operation not permitted` on
  `./data/metrics.tinyflux`, and from that moment every single tick failed with
  `ValueError: I/O operation on closed file` — 2,171 consecutive failures with no
  successful write in between, until the service was restarted. The chain is
  worth writing out because every link is ordinary on its own:

  1. `deploy/install.sh` created the `lxdmon` service user and made the data
     directory group-writable, but left the files themselves owned by `ubuntu`.
     Group write is enough for SQLite and enough for appending to TinyFlux, so
     everything looked correct for fourteen hours.
  2. TinyFlux implements a delete as "write the survivors to a temp file, then
     `shutil.copy` that over the original". `shutil.copy` is `copyfile` followed
     by `copymode`, and `copymode` is a `chmod`. **Only a file's owner may chmod
     it.** `lxdmon` could write the file but did not own it, so the chmod raised
     EPERM.
  3. `CSVStorage._swap_temp_with_primary` closes the primary handle *before* the
     copy and reopens it *after*, with no `try/finally` in between. The copy
     raised, so the reopen never ran and the handle stayed closed.
  4. A delete also invalidates TinyFlux's index. A closed handle plus an
     invalidated index is terminal: the next write triggers a reindex, the
     reindex seeks on the closed handle, and it raises. Forever. (A closed handle
     with a *valid* index silently recovers, which is why this took a specific
     combination to reproduce.)
  5. The collector held that one dead instance for the process lifetime, and
     `flush()` wrote through it directly.

  The reason it was silent is the sharpest part. `tick()` upserts `metrics_latest`
  *before* it flushes points, so the snapshot table kept updating on schedule. The
  dashboard showed live, non-stale metrics for every container the entire time.
  Only history stopped, and nothing looks at history often enough to notice.

- **Fixed at both ends rather than either one.** The trigger is fixed by
  `chown`ing the data files to the service user in `install.sh`, so the chmod
  inside TinyFlux's swap is one the process is allowed to make. That alone would
  close this particular bug, but it would leave the same trap armed for any other
  failure inside that swap — a full disk, a read-only mount — so the collector no
  longer trusts a long-lived handle either. `Collector.live_tsdb()` is now the
  only place the instance is handed out, and it checks the handle before every
  use; `reset_tsdb()` throws the instance away after a failed pass. The retention
  thread takes the collector rather than a captured reference, so a replacement is
  visible to both sides instead of only to whoever swapped it.

- **A write that fails retries once against a fresh instance, then requeues.**
  Silently dropping points is what made six hours of loss invisible, so the last
  resort is now an ERROR log and points that stay queued for the next tick. The
  retry can write the same batch twice if the first attempt partly succeeded; that
  is deliberate and matches the choice already made in `compact()`, which writes
  summaries before deleting raw points so an interrupted run duplicates data
  rather than losing it. A duplicate sample averages to the same value in a
  5-minute bucket. A missing one cannot be recovered at all.

- **The queue is bounded.** Requeueing forever would trade silent data loss for an
  eventual OOM, which is not obviously the better bug. Past `MAX_PENDING_POINTS`
  the oldest points are dropped and the drop is logged at ERROR — bounded, and
  loud about it.

- **A successful rewrite tightens the file mode, so retention puts it back.**
  Once the ownership fix let the swap complete, the copy started succeeding — and
  carried the temp file's `0600` onto the metrics file, locking every other member
  of the group out of a file the service still owned. `run_retention` now restores
  the mode in a `finally`, because a pass that failed half way rewrote the file
  just as much as one that finished. This was found by running the real pass as
  the real service user, not by any test.

- **The retention interval is configurable now.** It was a bare hourly constant,
  which meant a deployment could not be observed doing the thing that broke it
  without waiting an hour. `COLLECTOR_RETENTION_INTERVAL_SECONDS` exists so a real
  service can be watched completing real passes in minutes.

- **`security.privileged` and `security.nesting` are stated at create time, not
  inherited.** A final review of the code found that neither flag appeared
  anywhere in `backend/app/`: the create config sent `limits.memory` and
  `limits.cpu` and nothing else, so containers were unprivileged and un-nested
  only because that is what LXD 5.0 happens to default to. That is a property of
  the platform, not of this app — a host profile that set either key, or a future
  release that changed a default, would silently move the boundary with nothing
  here to notice. Both are now written explicitly as the strings `"false"`
  (LXD reads config values as strings; a Python bool would serialise to `"True"`).
  Confirmed against the real daemon: a container created after the change returns
  `false` from `lxc config get <name> security.privileged` and
  `security.nesting`, where one created before the change returns empty for both.
