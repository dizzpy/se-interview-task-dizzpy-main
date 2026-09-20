# Running this project

Everything you need to start, stop and check the app. Written against the real
`lxd-box` VM it was developed on.

---

## 1. The mental model

Three processes, and the dashboard is the one people forget:

| Process | Binds | What it does | Managed by |
| --- | --- | --- | --- |
| **API** | `:8000` | Falcon/uvicorn, serves every `/containers`, `/auth`, `/metrics` route | systemd `monitor-api` |
| **Collector** | nothing | polls LXD every 10s, writes SQLite + TinyFlux | systemd `monitor-collector` |
| **Dashboard** | `:4321` | static Astro build, the UI you actually look at | **manual — no systemd unit** |

The collector binds no port, so it never conflicts with anything. **Only one
process may hold `:8000`** — that is the single rule behind almost every
"it stopped working" moment.

You browse from your Mac through an SSH tunnel, so there are two sets of ports:
what the VM binds, and what your browser uses.

---

## 2. Start it (the normal case)

The two systemd services are `enabled`, so they come back on their own after a
reboot. The dashboard does not — start it yourself.

```bash
# on lxd-box
sudo systemctl start monitor-api monitor-collector

cd ~/se-interview-task-dizzpy/dashboard
npm run build
npx astro preview --host 127.0.0.1 --port 4321
```

Leave that last command running, or background it:

```bash
nohup npx astro preview --host 127.0.0.1 --port 4321 > /tmp/dashboard.log 2>&1 &
```

### The tunnel, from your Mac

```bash
ssh -L 9000:localhost:8000 -L 9001:localhost:4321 lxd-box
```

Then open **<http://127.0.0.1:9001>** and sign in with Google.

---

## 3. Check it is actually up

```bash
systemctl is-active monitor-api monitor-collector     # want: active active
curl -s http://127.0.0.1:8000/health                  # want: {"status": "ok"}
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:4321/   # want: 200
```

If all three are good and the browser still fails, it is the tunnel or the URL
config — see section 8.

---

## 4. Developing

### Backend

`:8000` is taken by systemd, so hand it over first:

```bash
sudo systemctl stop monitor-api

cd ~/se-interview-task-dizzpy/backend
source .venv/bin/activate
scripts/dev.sh 8000            # uvicorn --reload

# when you are done
sudo systemctl start monitor-api
```

Skipping the `stop` gives you `[Errno 98] Address already in use`. That is the
expected result, not a bug.

Leave the collector running while you do this. It writes through a different
path and keeps the dashboard's metrics fresh.

### Dashboard

No conflict, no need to touch systemd, hot reload included:

```bash
cd ~/se-interview-task-dizzpy/dashboard
npm run dev                    # also :4321, replaces the preview server
```

Stop any `astro preview` first, or it will pick a different port and the tunnel
will point at nothing.

### Collector by hand

```bash
cd ~/se-interview-task-dizzpy/backend
source .venv/bin/activate
set -a && . ../.env && set +a
python -m collector
```

Stop the service first (`sudo systemctl stop monitor-collector`) so two
collectors are not writing the same files. Note that retention will fail when
run this way — see section 9.

---

## 5. Tests

```bash
cd ~/se-interview-task-dizzpy/backend
source .venv/bin/activate

python -m pytest tests/ -q                                   # 324 tests
python -m pytest tests/ --cov=app --cov=collector --cov-report=term-missing
python -m pytest tests/test_collector.py -q -k retention     # one file, one filter
```

Nothing in the suite touches the real LXD daemon or the real database — every
test gets its own temp SQLite and TinyFlux file.

```bash
cd ~/se-interview-task-dizzpy/dashboard
npx astro check                # typecheck, want 0 errors
npm run build
```

---

## 6. First-time setup on a fresh machine

```bash
git clone <repo> && cd se-interview-task-dizzpy
cp .env.example .env
# fill in GOOGLE_OAUTH_*, SESSION_SECRET, BOOTSTRAP_ADMIN_EMAIL

cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py           # creates data/app.db, safe to re-run

cd ../dashboard
npm ci
npm run build
```

Requires Python 3.10+, Node 22+, and LXD reachable on its unix socket.

`init_db.py` is idempotent — running it twice applies nothing the second time.
TinyFlux creates `data/metrics.tinyflux` lazily on the collector's first write,
so it not existing yet is normal.

### Installing the systemd services

```bash
sudo bash deploy/install.sh
```

That creates the `lxdmon` system user, adds it to the `lxd` and `ubuntu` groups,
runs `init_db.py` if there is no database, installs both units, and
`enable --now`s them. Safe to re-run.

**It also `chown`s `backend/data` to `lxdmon`, which matters more than it
looks** — see section 9.

### First sign-in

`BOOTSTRAP_ADMIN_EMAIL` becomes admin on first sign-in, but only while the
database has zero admins. Everyone else must be invited from the Users page
first; an uninvited Google account lands on `/not-invited` and no row is
created for it.

---

## 7. Service admin

```bash
sudo systemctl restart monitor-api          # after changing backend code
sudo systemctl restart monitor-collector

sudo journalctl -u monitor-collector -f     # follow
sudo journalctl -u monitor-api -n 50        # last 50 lines
sudo journalctl -u monitor-collector --since "2026-08-13 18:00:00"
```

`journalctl --since` will not parse `date -Is` output (the `T` and the `+05:30`
offset). Use `"YYYY-MM-DD HH:MM:SS"`.

The API has no `--reload`, so **backend edits need a restart** to take effect.

---

## 8. When it does not work

**`Address already in use` on :8000**
systemd already has it. `sudo systemctl stop monitor-api`.

**Dashboard loads but every panel shows a network or CORS error**
Three values must agree, and they are the usual culprit:

| `.env` | Must be | Why |
| --- | --- | --- |
| `PUBLIC_API_BASE_URL` | `http://127.0.0.1:9000` | baked into the JS bundle at **build** time |
| `GOOGLE_OAUTH_REDIRECT_URI` | `http://127.0.0.1:9000/auth/google/callback` | must also match the Google console exactly |
| `DASHBOARD_BASE_URL` | `http://127.0.0.1:9001` | the only origin the API's CORS allows |

`PUBLIC_API_BASE_URL` is compiled in, so **after changing it you must
`npm run build` again** — restarting the server is not enough.

**Sign-in redirects somewhere wrong**
`DASHBOARD_BASE_URL` is where the OAuth callback sends the browser. If it does
not match the port you are browsing on, you land nowhere useful.

**Nothing on :4321**
Nothing is serving the dashboard. Most likely cause after a reboot, because
there is no unit for it. Rebuild and start the preview server (section 2).

**Metrics say "stale" / history is empty**
The collector is not running: `systemctl status monitor-collector`. The
container list keeps showing its last snapshot with an amber stale strip rather
than going blank, so a dead collector looks like slightly old data, not an error.

**Charts empty on a container you just made**
Expected. The collector writes a point every 10s, so a chart needs ~a minute of
samples before there is a line to draw.

**`/host/capacity` or `/usage` returns 503**
LXD is unreachable. Check `lxc list` works, and that whoever runs the API is in
the `lxd` group.

---

## 9. Two things that will surprise you

**The data directory is owned by `lxdmon`, not by you.**
`deploy/install.sh` sets this deliberately. TinyFlux deletes data by rewriting
the whole file with `shutil.copy`, which ends in a `chmod`, and **only a file's
owner may chmod it**. When the files were owned by `ubuntu` while the service
ran as `lxdmon`, that chmod failed, TinyFlux left its file handle closed, and
the collector silently wrote nothing for six hours while the dashboard still
showed live metrics. Full write-up in `notes/decisions.md`.

The consequence is the mirror image: **running the collector by hand as `ubuntu`
cannot complete a retention pass**, because now you are the one who does not own
the file. It is no longer fatal (the pass fails, the handle is discarded,
polling continues) but retention is effectively production-only. Either let the
service do it, or take ownership first:

```bash
sudo chown -R ubuntu:ubuntu backend/data      # for hand-running
sudo chown -R lxdmon:ubuntu backend/data      # to hand it back
```

**Retention runs hourly and you can make it faster.**
`COLLECTOR_RETENTION_INTERVAL_SECONDS` (default 3600) exists so you can watch a
real pass happen instead of waiting an hour:

```bash
sudo mkdir -p /etc/systemd/system/monitor-collector.service.d
sudo tee /etc/systemd/system/monitor-collector.service.d/99-retention.conf <<'EOF'
[Service]
Environment=COLLECTOR_RETENTION_INTERVAL_SECONDS=120
EOF
sudo systemctl daemon-reload && sudo systemctl restart monitor-collector

# undo
sudo rm -rf /etc/systemd/system/monitor-collector.service.d
sudo systemctl daemon-reload && sudo systemctl restart monitor-collector
```

A pass only rewrites the file when it has raw points older than 24h to compact,
so a fresh install logs `raw_removed: 0` and does no real work.

---

## 10. Where things live

```
backend/
  app/                 API: resources, middleware, services, tsdb
  collector/           the polling daemon (python -m collector)
  scripts/dev.sh       dev server with --reload
  scripts/init_db.py   migrations
  data/                app.db + metrics.tinyflux   (owned by lxdmon)
dashboard/
  src/pages/           routes
  src/islands/         vanilla TS, one per interactive area
  dist/                the built site you serve
deploy/
  install.sh           idempotent installer
  monitor-*.service    the two units
notes/
  decisions.md         why things are the way they are
  gaps.md              known limitations, stated plainly
.env                   not in git, config lives here
```

---

## 11. Ports, in one table

| | VM binds | Browser uses | Set by |
| --- | --- | --- | --- |
| API | `0.0.0.0:8000` | `127.0.0.1:9000` | `BACKEND_PORT`, tunnel |
| Dashboard | `127.0.0.1:4321` | `127.0.0.1:9001` | `DASHBOARD_PORT`, tunnel |
