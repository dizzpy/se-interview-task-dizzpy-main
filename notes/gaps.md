# Known gaps

- **Client IP in `sessions.ip` and `audit_log.ip` is not the real client.**
  Both record `req.remote_addr`, which is the last hop, not the browser. In the
  current dev setup every request arrives through an ssh tunnel, so every row
  reads `127.0.0.1`; behind a reverse proxy it would read the proxy's address.
  That makes the IP useless for the "destructive actions leave a trail"
  requirement. Fix is to read `X-Forwarded-For`, but only when the request came
  from a proxy we trust — clients can set that header freely, so trusting it
  unconditionally would let anyone forge their own audit trail. Needs a
  configurable trusted-proxy list before it is worth switching on.

- **The TinyFlux file is rewritten non-atomically, and the API reads it from a
  different process.** `CSVStorage` implements a delete as
  `shutil.copy(temp, path)` onto the live file rather than an atomic rename, so
  during the collector's hourly retention pass a `GET /containers/{id}/history`
  in the API process can read a half-written file. In-process this is fully
  serialised by a lock, but the lock cannot span two processes. The read path
  therefore catches the parse error, retries once, and degrades to an empty
  series rather than returning a 500 — a chart that briefly renders nothing
  instead of a failed request. The real fix is for retention to write to a
  temporary file and `os.replace()` it into place, which is atomic on POSIX and
  would make a concurrent reader see either the old file or the new one; that
  means either patching around TinyFlux's storage layer or holding the retention
  output in a second file the readers are pointed at. Not worth it at this size,
  but it is the reason the retry exists.

- **The exec rate limit is per API process, so it multiplies by worker count.**
  The counter is an in-memory dict in `resources/terminal.py`. Run under a single
  uvicorn worker, which is how this is deployed, ten calls a minute is ten calls a
  minute. Run with `--workers 4` and a user gets forty, because each process keeps
  its own dict and nothing shares state between them. The fix is to move the
  window into SQLite (a small `exec_calls` table pruned on read) or in front of the
  app entirely; both are more machinery than a single-worker deployment needs, but
  the limit silently weakening is exactly the kind of thing that goes unnoticed
  when someone later scales the process count.

- **The 64KB output cap protects the response, not the API's memory.** pylxd's
  `instance.execute()` buffers the whole of stdout and stderr before returning, so
  by the time `_cap` truncates, the full output has already been held in the API
  process. A command emitting hundreds of megabytes inside the five second window
  would be capped in the reply and still spike memory. pylxd does expose
  `stdout_handler`/`stderr_handler` callbacks that receive output as it streams,
  which is where a real cap belongs — stop accumulating once the budget is spent.
  Not worth it for an allowlist of read-only commands with a five second ceiling,
  but the cap is doing less than it appears to.

- **A concurrent create of the *same name* is settled by LXD, not by us.**
  `active_name_exists` runs before the LXD call and `containers.lxd_name` has no
  unique constraint (a soft-deleted row deliberately keeps its name, so it cannot
  have one as written). Two requests for the same name could therefore both pass
  that check. In practice LXD refuses the second create — names are unique there
  and it enforces that atomically — so the second request gets a 400 and never
  reaches the insert. It is worth naming because the app is relying on an external
  system for a uniqueness guarantee rather than holding it itself; a partial unique
  index on `(lxd_name) WHERE deleted_at IS NULL` would close it locally.

- **`metrics_latest` keeps a `stale = 1` row for a soft-deleted container.** The
  collector deliberately never writes to a soft-deleted row, so the last
  snapshot before the container vanished is left behind flagged stale. Nothing
  reads it — every visibility query filters on `deleted_at IS NULL` — but the
  row is dead weight that a cleanup pass should eventually collect.

- **TinyFlux leaves its own instance unusable if anything fails inside a delete,
  and we work around that rather than fix it.**
  `CSVStorage._swap_temp_with_primary` closes the primary handle, copies the temp
  file over the original, and reopens — with no `try/finally`, so a copy that
  raises leaves the handle closed and never reopens it. The collector now checks
  the handle before every use and discards the instance after a failed pass, which
  makes the failure survivable, but the library still has no way to report "this
  instance is dead" and we are detecting it by reaching into `storage._handle`.
  That is a private attribute and a TinyFlux upgrade could rename it; the check is
  written defensively (`getattr` chain, treats "cannot tell" as closed) so the
  worst case is an unnecessary reopen rather than a crash. This cost six hours of
  silent data loss once and is written up in full in `decisions.md`.

- **A failed retention pass leaks one temp file.** TinyFlux's `temp_storage_op`
  decorator calls `_cleanup_temp_storage()` after the operation but not in a
  `finally`, and `_init_temp_storage` opens its `NamedTemporaryFile` with
  `delete=False`. An exception mid-pass therefore leaves one file behind in the
  temp directory, measured at exactly one per failed pass. The systemd units set
  `PrivateTmp=yes`, so these land in a per-service private `/tmp` that is
  destroyed on restart, which bounds the leak to one service lifetime by accident
  rather than by design. Fixing it properly means either patching the decorator or
  cleaning the directory ourselves, and neither is worth it while the pass is
  expected to succeed.

- **The retry on a failed write can write the same batch twice.** If the first
  attempt partly succeeded before raising, the retry appends the same points
  again, so a series can hold two identical samples at one timestamp. This is a
  deliberate at-least-once choice, consistent with `compact()` writing summaries
  before deleting the raw points it summarised. Two identical values average to
  the same number in a 5-minute bucket, so the effect on any chart is nil; the
  alternative is losing the sample, which is not recoverable. Exactly-once would
  need the write path to be idempotent — a point identity TinyFlux could
  de-duplicate on — which its append-only CSV storage does not offer.

- **Only the service user can complete a retention rewrite now.** The data files
  are owned by `lxdmon` so that the chmod inside TinyFlux's swap is one the
  service is allowed to make. The consequence is the mirror image: a developer
  running the collector by hand as `ubuntu` cannot chmod a file owned by
  `lxdmon`, so a retention pass started from `scripts/dev.sh` hits the same EPERM
  that started all of this. It is no longer fatal — the pass fails, the handle is
  discarded, and polling continues — but it does mean retention is effectively a
  production-only path unless the dev user takes ownership of the files first.
  Deploying out of `/home` to a directory the service owns outright would remove
  the split entirely.
