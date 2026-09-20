import logging
import os
import signal
import threading
import time

from app.db.repos import audit, containers as containers_repo, metrics as metrics_repo
from app.db.sqlite import get_connection
from app.services import lxd_client
from app.tsdb import retention, store

DEFAULT_POLL_INTERVAL_SECONDS = 10

# a retention pass rewrites the tinyflux file, and killing it mid-rewrite is what would actually lose data
RETENTION_SHUTDOWN_TIMEOUT_SECONDS = 300

# roughly six hours of ticks for a small fleet, enough to ride out a long outage without growing without bound
MAX_PENDING_POINTS = 10000

# any typed lxd failure means this tick has no fresh data, and none of them is a reason to stop polling
LXD_ERRORS = (lxd_client.LXDUnavailable, lxd_client.LXDNotFound, lxd_client.LXDOperationFailed)

log = logging.getLogger("collector")


def poll_interval_seconds():
    return int(
        os.environ.get("COLLECTOR_POLL_INTERVAL_SECONDS", DEFAULT_POLL_INTERVAL_SECONDS)
    )


# holds the state a single tick cannot derive on its own, which is the previous cpu counter and the host size
class Collector:
    def __init__(self, conn, tsdb, tsdb_lock=None):
        self.conn = conn
        self.tsdb = tsdb
        self.tsdb_lock = tsdb_lock or threading.Lock()
        self.pending = []
        self.cpu_samples = {}
        self.host_cores = 0

    # the single place the shared instance is handed out, so a handle a failed pass left closed is replaced here
    # rather than being written through by whichever caller reaches it first
    def live_tsdb(self):
        if self.tsdb is not None and not store.is_closed(self.tsdb):
            return self.tsdb

        log.warning("the tinyflux handle was closed, reopening it before use")
        self.tsdb = store.open_db()
        return self.tsdb

    # called after anything that may have left the instance half-swapped, so the next handout opens a clean one
    def reset_tsdb(self):
        store.close_quietly(self.tsdb)
        self.tsdb = None

    # one poll: read lxd, reconcile the rows against it, then write a point and a snapshot per container
    def tick(self, now=None):
        now = now or store.utcnow()

        try:
            client = lxd_client.get_client()
            instances = lxd_client.list_instance_metrics(client)
        except LXD_ERRORS as exc:
            log.warning("lxd unavailable, keeping the last snapshot and flagging it stale: %s", exc)
            metrics_repo.mark_all_stale(self.conn)
            return 0

        self._learn_host_cores(client)

        seen = set()
        points = []
        for snapshot in instances:
            lxd_uuid = snapshot["lxd_uuid"]

            # an instance too old to carry volatile.uuid has no stable key, so there is nothing safe to reconcile
            if not lxd_uuid:
                log.warning("skipping %s, lxd reports no volatile.uuid", snapshot["lxd_name"])
                continue

            seen.add(lxd_uuid)
            row = self._reconcile(snapshot)
            if row is None:
                continue

            fields = self._fields(snapshot, now)
            points.append(store.make_point(lxd_uuid, fields, when=now))
            metrics_repo.upsert(
                self.conn,
                row["id"],
                dict(fields, status=snapshot["status"]),
                collected_at=now.isoformat(),
                stale=0,
            )

        self.flush(points)
        self._mark_vanished(seen)
        return len(points)

    # a retention pass rewrites the whole tinyflux file, so a tick queues its points rather than blocking on it
    def flush(self, points=()):
        self.pending.extend(points)
        if not self.pending:
            return 0

        if not self.tsdb_lock.acquire(blocking=False):
            log.info("tsdb busy with retention, %d points queued", len(self.pending))
            self._trim_pending()
            return 0

        try:
            return self._write_pending()
        finally:
            self.tsdb_lock.release()

    # one retry against a freshly opened instance, because a handle closed by a failed swap is only visible here
    def _write_pending(self):
        for attempt in (1, 2):
            try:
                written = store.write_points(self.pending, db=self.live_tsdb())
                self.pending = []
                return written
            except ValueError as exc:
                log.warning(
                    "tinyflux write failed on attempt %d, reopening and retrying: %s", attempt, exc
                )
                self.reset_tsdb()

        # the points stay queued for the next tick, dropping them here is what made the original bug silent
        log.error(
            "tinyflux write failed twice, %d points stay queued for the next tick", len(self.pending)
        )
        self._trim_pending()
        return 0

    # an unbounded queue would trade silent data loss for an eventual oom, so the oldest points go first and loudly
    def _trim_pending(self):
        if len(self.pending) <= MAX_PENDING_POINTS:
            return

        dropped = len(self.pending) - MAX_PENDING_POINTS
        self.pending = self.pending[-MAX_PENDING_POINTS:]
        log.error("dropped the %d oldest queued points, the tsdb has been unwritable for too long", dropped)

    # the cpu percentage needs a denominator, and a container with no limits.cpu is bounded by the whole host
    def _learn_host_cores(self, client):
        if self.host_cores:
            return

        try:
            self.host_cores = lxd_client.host_capacity(client)["cpu"]["total_cores"] or 1
        except LXD_ERRORS as exc:
            log.warning("could not read host core count, assuming 1: %s", exc)
            self.host_cores = 1

    # lxd only reports cumulative cpu nanoseconds, so a percentage exists only between two consecutive samples
    def _cpu_percent(self, snapshot, now):
        usage_ns = snapshot["cpu_usage_ns"]
        previous = self.cpu_samples.get(snapshot["lxd_uuid"])
        self.cpu_samples[snapshot["lxd_uuid"]] = (usage_ns, now)

        if previous is None:
            return 0.0

        previous_ns, previous_at = previous
        elapsed = (now - previous_at).total_seconds()

        # a restarted container resets the counter, which would otherwise read as a large negative delta
        if elapsed <= 0 or usage_ns < previous_ns:
            return 0.0

        cores = snapshot["cpu_cores"] or self.host_cores or 1
        busy_fraction = (usage_ns - previous_ns) / (elapsed * 1e9 * cores)
        return round(min(max(busy_fraction * 100.0, 0.0), 100.0), 2)

    def _fields(self, snapshot, now):
        return {
            "cpu_pct": self._cpu_percent(snapshot, now),
            "mem_used_mb": snapshot["mem_used_mb"],
            "mem_limit_mb": snapshot["mem_limit_mb"],
            "disk_used_mb": snapshot["disk_used_mb"],
            "disk_limit_mb": snapshot["disk_limit_mb"],
            "rx_bytes": snapshot["rx_bytes"],
            "tx_bytes": snapshot["tx_bytes"],
            "procs": snapshot["procs"],
            "state_code": snapshot["state_code"],
        }

    # rows are keyed on lxd_uuid, which is exactly why a rename is an update here and never a second row
    def _reconcile(self, snapshot):
        row = containers_repo.get_by_uuid(self.conn, snapshot["lxd_uuid"])

        if row is None:
            row = containers_repo.adopt(self.conn, snapshot)
            audit.record(
                self.conn,
                None,
                "container.adopted",
                "container",
                row["id"],
                details={"name": row["lxd_name"], "lxd_uuid": row["lxd_uuid"]},
            )
            log.info("adopted %s from lxd with no owner", row["lxd_name"])
            return row

        # a delete is a human decision, so the collector never writes to a row that has already been removed
        if row["deleted_at"] is not None:
            return None

        if row["lxd_name"] != snapshot["lxd_name"]:
            previous_name = row["lxd_name"]
            row = containers_repo.update_name(self.conn, row["id"], snapshot["lxd_name"])
            audit.record(
                self.conn,
                None,
                "container.renamed",
                "container",
                row["id"],
                details={"from": previous_name, "to": snapshot["lxd_name"]},
            )
            log.info("reconciled rename %s -> %s", previous_name, snapshot["lxd_name"])

        return row

    # soft delete only, the audit trail and the collected history stay resolvable after the instance is gone
    def _mark_vanished(self, seen):
        for row in containers_repo.list_active(self.conn):
            if row["lxd_uuid"] is None or row["lxd_uuid"] in seen:
                continue

            containers_repo.soft_delete(self.conn, row["id"])
            audit.record(
                self.conn,
                None,
                "container.vanished",
                "container",
                row["id"],
                details={"name": row["lxd_name"], "lxd_uuid": row["lxd_uuid"]},
            )
            log.info("%s no longer exists in lxd, marked deleted", row["lxd_name"])


# a full pass takes minutes at steady state, so it holds the tsdb lock and lets the poll loop keep running
def _retention_pass(collector):
    with collector.tsdb_lock:
        try:
            log.info("retention run: %s", retention.run_retention(db=collector.live_tsdb()))
        except Exception:
            # a delete that failed part way leaves the handle closed, so the instance is dropped rather than reused
            log.exception("retention run failed, discarding the tinyflux handle it may have closed")
            collector.reset_tsdb()


# both stores are opened once for the process lifetime, reopening the tsdb every tick would re-index the file
def run(stop=None):
    stop = stop or threading.Event()
    interval = poll_interval_seconds()

    conn = get_connection()
    # the collector is the only owner of the instance from here on, so a replacement is visible to the pass too
    collector = Collector(conn, store.open_db(), threading.Lock())
    retention_thread = None
    retention_interval = retention.retention_interval_seconds()
    next_retention_at = time.monotonic() + retention_interval

    log.info("collector polling lxd every %ss", interval)
    try:
        while not stop.is_set():
            started = time.monotonic()

            # an unexpected error in one tick must not end the loop, the next tick may well succeed
            try:
                log.debug("tick polled %d containers", collector.tick())
            except Exception:
                log.exception("collector tick failed")

            # never starts a second pass on top of one still running, which would deadlock on the same lock
            if time.monotonic() >= next_retention_at and not _is_running(retention_thread):
                retention_thread = threading.Thread(
                    target=_retention_pass, args=(collector,), name="retention", daemon=True
                )
                retention_thread.start()
                next_retention_at = time.monotonic() + retention_interval

            # sleeps the remainder of the interval so a slow tick does not push the whole schedule out
            stop.wait(max(interval - (time.monotonic() - started), 0))
    finally:
        # the tsdb cannot be closed under a running pass, so wait for it and then land whatever is queued
        if _is_running(retention_thread):
            log.info("waiting for the retention pass to finish")
            retention_thread.join(timeout=RETENTION_SHUTDOWN_TIMEOUT_SECONDS)
        collector.flush()
        collector.reset_tsdb()
        conn.close()
        log.info("collector stopped")


def _is_running(thread):
    return thread is not None and thread.is_alive()


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    stop = threading.Event()

    # systemd sends SIGTERM, so the loop finishes the tick it is in and closes both stores rather than being killed
    def request_stop(signum, frame):
        log.info("signal %s received, stopping after this tick", signum)
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    run(stop)
