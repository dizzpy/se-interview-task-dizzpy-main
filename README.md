# Hobby Server Monitor

An admin dashboard and control panel for LXD containers running on a single
on-premises server. Built for the RoboticGen SE Intern task.

Two constraints ran through every decision below. The tool runs on the same
machine it monitors, so it has to stay light. It also holds container-level
privileges, so authentication, authorization, and input handling had to be
correct rather than merely present.

---

## Contents

- [Setup](#setup)
- [Architecture](#architecture)
- [Data model](#data-model)
- [API reference](#api-reference)
- [Security notes](#security-notes)
- [Configuration](#configuration)

---

## Setup

Tested on Ubuntu 22.04.5 LTS (aarch64, Multipass VM), LXD 5.0.8, Python
3.10.12, Node 22.23.2. Anything close to these versions should work.

### 1. Prerequisites

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
sudo snap install lxd
sudo lxd init --minimal
```

Confirm LXD is reachable:

```bash
lxc list
```

### 2. Google OAuth credentials

1. [Google Cloud Console](https://console.cloud.google.com), new project.
2. APIs & Services, OAuth consent screen, External, add yourself as a test
   user. This keeps the app in Testing mode, which is invite-only by
   construction.
3. APIs & Services, Credentials, Create OAuth client ID, Web application.
   - Authorized JavaScript origin: `http://localhost:4321`
   - Authorized redirect URI: `http://localhost:8000/auth/google/callback`
4. Copy the Client ID and Client Secret.

If developing through an SSH tunnel (see below), also add the tunnel port
equivalents, for example `http://127.0.0.1:9000/auth/google/callback` and
`http://127.0.0.1:9001`. Google requires the redirect URI used by the
browser to match exactly.

### 3. Clone and configure

```bash
git clone https://github.com/RoboticGen/se-interview-task-dizzpy.git
cp .env.example .env
```

Fill in `.env`:

- `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`: from step 2.
- `SESSION_SECRET`: `python3 -c "import secrets; print(secrets.token_hex(32))"`
- `BOOTSTRAP_ADMIN_EMAIL`: your own Google account email.

### 4. Backend

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py
scripts/dev.sh 8000
```

`init_db.py` creates `data/app.db` and is safe to run more than once.

### 5. Dashboard

```bash
cd dashboard
npm ci
npm run dev -- --host 0.0.0.0
```

### 6. Sign in

Open `http://localhost:4321` (or your tunnel's dashboard port) and click
Sign in with Google, using the `BOOTSTRAP_ADMIN_EMAIL` account. It becomes
Admin automatically on first sign-in. See [Security notes](#security-notes)
for why that mechanism cannot be abused. Every other account must be
invited from the Users page before it can sign in at all.

### Developing behind an SSH tunnel

If the app runs inside a VM, as it did during development (Multipass on
macOS, since LXD does not run natively on macOS), Google will not redirect
to a private IP. Tunnel instead:

```bash
ssh -L 9000:localhost:8000 -L 9001:localhost:4321 <vm-host>
```

Then set `PUBLIC_API_BASE_URL`, `GOOGLE_OAUTH_REDIRECT_URI`, and
`DASHBOARD_BASE_URL` in `.env` to the `127.0.0.1:9000` and `127.0.0.1:9001`
tunnel ports, matching whatever the browser actually reaches, and add the
same values as an additional entry in the Google Console. See
[`RUNNING.md`](RUNNING.md) for full day-to-day operational detail: starting,
stopping, developing against, and troubleshooting a running deployment.

### Deploying with systemd

```bash
sudo bash deploy/install.sh
```

Creates a dedicated `lxdmon` system user, runs migrations if `data/app.db`
does not exist, installs and enables both services. Both come back on their
own after a reboot. This was verified directly by rebooting the actual
development VM and confirming `systemctl status monitor-api
monitor-collector` showed both `active (running)` with no manual
intervention.

---

## Architecture

```mermaid
flowchart TB
    subgraph Browser["Mac(Brave Browser)"]
        UI[Dashboard UI]
    end

    subgraph Tunnel["SSH Tunnel, dev only"]
        T1["127.0.0.1:9000 to :8000"]
        T2["127.0.0.1:9001 to :4321"]
    end

    subgraph VM["lxd-box, Ubuntu 22.04"]
        subgraph Dashboard["Astro, :4321"]
            Pages[Static pages plus vanilla TS islands]
        end

        subgraph API["Falcon/uvicorn, :8000, systemd: monitor-api"]
            MW["CORS, then Authn, then Authz middleware"]
            Res[Resources: auth, containers, metrics, users, terminal]
        end

        subgraph Collector["python -m collector, systemd: monitor-collector"]
            Poll[Poll every 10s]
            Retain[Retention: hourly compaction]
        end

        SQLite[("SQLite, app.db: users, sessions,
containers, audit_log, metrics_latest")]
        TinyFlux[("TinyFlux, metrics.tinyflux: history")]
        LXDSock[["LXD unix socket"]]
    end

    UI <--> T2 <--> Pages
    UI <--> T1 <--> Res
    Res <--> MW
    Res -->|"reads only, never LXD for metrics"| SQLite
    Res -->|"reads, capped at 400pts"| TinyFlux
    Res -->|"writes only: create, start, stop, exec"| LXDSock

    Poll -->|"reads every 10s"| LXDSock
    Poll --> SQLite
    Poll --> TinyFlux
    Retain --> TinyFlux
```

This diagram is written as Mermaid, so it renders as a real diagram directly
on GitHub with no extra image file needed. An editable draw.io copy was also
produced during development for quick visual review; if you want a
standalone PNG or SVG for a slide, open the Mermaid block above in the
[Mermaid Live Editor](https://mermaid.live) or draw.io and export from
there.

**The one decision that shapes everything else:** the collector is a
standalone process, and it is the only thing that polls LXD for metrics.
The API never touches LXD to answer a read. It reads `metrics_latest`, a
snapshot table the collector keeps current, and TinyFlux for history. This
means:

- Dashboard cost is constant whether zero people or fifty are looking,
  since it is a cached row read either way.
- The collector runs independently of the API, non-negotiably. Killing the
  API does not stop metrics collection, and vice versa. Verified with a
  real `sudo reboot`: both services came back on their own with no
  dependency on each other's startup order beyond LXD itself being ready.
- When LXD is down, the API keeps serving from the last known snapshot,
  marked stale, rather than erroring. The dashboard shows an amber banner
  instead of going blank.

Write actions (create, start/stop/restart/freeze, delete, exec) go through
the API directly to LXD, since those are user-initiated and infrequent, not
worth routing through the collector.

### Auth flow

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as API
    participant G as Google
    participant D as SQLite

    B->>A: GET /auth/google/login
    A->>A: generate state, set oauth_state cookie
    A-->>B: 302 to Google
    B->>G: consent
    G-->>B: 302 to callback with code and state
    B->>A: GET /auth/google/callback
    A->>A: verify state matches cookie
    A->>G: exchange code for tokens
    A->>G: fetch userinfo, verified email required
    A->>D: lookup by email
    alt bootstrap email, zero admins exist
        A->>D: create as admin
    else invited or already active
        A->>D: activate or reuse
    else no matching row
        A-->>B: redirect to /not-invited, no session set
    end
    A->>D: create session, opaque token
    A-->>B: Set-Cookie session_id, redirect to dashboard
```

---

## Data model

### SQLite (`app.db`)

Seven tables total. `schema_migrations` is created by the migration runner,
not by a migration file itself. A migration file defining it caused a
genuine collision early in development, covered in `notes/decisions.md`.

**`users`**: `id`, `google_sub` (nullable until first sign-in), `email`
(unique), `name`, `picture`, `role` (`admin` or `user`), `status`
(`invited`, `active`, or `revoked`), `quota_ram_mb`, `quota_cpu_cores`,
`quota_disk_gb`, `invited_by`, `created_at`.

**`sessions`**: `id` (opaque token, primary key), `user_id`, `created_at`,
`expires_at`, `user_agent`, `ip`.

**`containers`**: `id`, `lxd_uuid` (unique, the real key, since LXD names
are renameable), `lxd_name`, `owner_user_id`, `description`, `created_at`,
`deleted_at` (soft delete). From `002_container_limits.sql`: `ram_mb`,
`cpu_cores`, `disk_gb` (the allocated limits, mirrored from LXD so the
quota check runs in one SQLite transaction without calling LXD), `image`,
`storage_pool`, `network`.

**`container_access`**: composite key `(container_id, user_id)`,
`granted_at`, `granted_by`.

**`audit_log`**: `id`, `actor_user_id`, `action`, `target_type`,
`target_id`, `details_json`, `ts`, `ip`.

**`metrics_latest`**: `container_id` (primary key), `snapshot_json`,
`collected_at`, `stale`. One row per container, overwritten every collector
tick.

**`schema_migrations`**: `version`, `applied_at`.

Indexes: `idx_containers_owner (owner_user_id, deleted_at)` and
`idx_container_access_user (user_id)`. Both back the "which containers can
this user see" query that runs on nearly every request.

### TinyFlux (`metrics.tinyflux`)

Default measurement, no custom name.

| Field | Value |
| --- | --- |
| Tag `cid` | the container's `lxd_uuid` |
| Tag `res` | `"raw"` or `"5m"` |
| Fields (all float) | `cpu_pct`, `mem_used_mb`, `mem_limit_mb`, `disk_used_mb`, `disk_limit_mb`, `rx_bytes`, `tx_bytes`, `procs`, `state_code` |

Missing values are written as `0.0`, never omitted, since TinyFlux requires
numeric fields.

**Retention:** raw points older than 24 hours are compacted into 5-minute
averages. State and limit fields carry the last value instead of averaging,
since averaging a state code would produce a state that does not exist.
5-minute points older than 30 days are dropped. A pass runs hourly. History
reads are capped server-side at 400 points regardless of what the client
requests. A 24-hour chart reads the 5-minute series, roughly 288 points,
never the raw 8,640.

---

## API reference

All endpoints except `/health` and the OAuth routes require a valid session
cookie. "admin, user" means both roles may call it, scoped to what that
role can see. "admin" means admin only.

| Endpoint | Method | Role | Description |
| --- | --- | --- | --- |
| `/health` | GET | public | Liveness probe |
| `/auth/google/login` | GET | public | Sets a state cookie, redirects to Google |
| `/auth/google/callback` | GET | public | Validates state, exchanges code, creates session. Uninvited accounts go to `/not-invited` |
| `/auth/me` | GET | admin, user | Caller's id, email, name, role |
| `/auth/logout` | POST | admin, user | Deletes the session row, clears cookie |
| `/host/capacity` | GET | admin, user | Live LXD memory, CPU, pools, bridges, images. 503 if LXD unreachable |
| `/containers` | GET | admin, user | Admin sees all. User sees owned plus granted, joined with live metrics |
| `/containers` | POST | admin | Creates in LXD then the row. Optional `owner_user_id` charges that user's quota |
| `/containers/{id}` | GET | admin, user | One container. 403 if not assigned, 404 if absent |
| `/containers/{id}` | PATCH | admin | `action` (start, stop, restart, freeze, unfreeze) or limit changes |
| `/containers/{id}` | DELETE | admin | Requires `?confirm=true`. Deletes in LXD, soft-deletes the row |
| `/containers/{id}/history` | GET | admin, user | TinyFlux series, `range` in 1h/6h/24h, capped at 400 points |
| `/containers/{id}/exec` | POST | admin, user | Allowlisted argv, 10 per minute per user, 64KB output cap, 5s in-container timeout |
| `/containers/{id}/access` | GET | admin | Lists grants on a container |
| `/containers/{id}/access` | POST | admin | Grants access |
| `/containers/{id}/access/{user_id}` | DELETE | admin | Revokes a grant |
| `/metrics/latest` | GET | admin, user | Snapshot per visible container |
| `/users` | GET | admin | All users with quota and allocation |
| `/users/invite` | POST | admin | Creates an invited user with an initial quota |
| `/users/{id}` | PATCH | admin | Role, status, or quota. 409 on demoting or revoking the last active admin |
| `/usage` | GET | admin | Host totals, per-user quota versus allocated, per-container consumption |

An undeclared HTTP verb on a route that has other verbs returns 405 Method
Not Allowed. Every resource declares its allowed methods and required role
explicitly, see [Security notes](#security-notes).

---

## Security notes

Full threat model: [`docs/threat-model.md`](docs/threat-model.md). Summary
below.

**Authorization is fail-closed by construction.** A shared `AuthzMiddleware`
runs on every request. Every resource class must declare an `auth`
attribute: `PUBLIC`, a role set, or a per-method role map. A resource with
no declaration raises 500, not a silent pass-through. A test
(`test_authz_coverage.py`) walks every registered route and asserts this,
so a route added later that forgets the declaration fails the test suite
rather than shipping open.

**Sessions are opaque tokens in a database table, not JWTs.** Logout is a
real `DELETE`. Revoking a user's status also invalidates their session on
the very next request, since the session lookup joins to `users` and
requires `status = 'active'`. Neither is possible with a bare JWT without
extra infrastructure.

**Invite-only means an uninvited sign-in creates no database row at all**,
not even a disabled one. The callback only activates a row that an admin
already created via invite, or the bootstrap admin path.

**The LXD privilege problem:** `pylxd` access to the LXD socket is
effectively root-equivalent on the host. The services run as a dedicated
`lxdmon` system user (no login shell, no home directory) under systemd with
`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`,
`PrivateTmp`, and `ReadWritePaths` scoped only to the data directory.
Containers are also explicitly created with `security.privileged=false` and
`security.nesting=false`, so this is asserted by the application rather
than relying on LXD's own defaults. `lxdmon`'s membership in group `ubuntu`
(needed to read the deployed code under `/home/ubuntu`) is broader than
ideal and documented as a known limitation. See the threat model for the
full discussion.

**The terminal is not the security boundary, container isolation is.**
Every command is parsed with `shlex`, never passed to a shell, checked
against an explicit binary allowlist, executed as an unprivileged uid
inside the container, rate-limited, capped in output size, and audited.
This is defense in depth on top of LXD's own container isolation, not a
replacement for it.

---

## Configuration

Every variable in `.env.example`:

| Variable | Purpose |
| --- | --- |
| `GOOGLE_OAUTH_CLIENT_ID` | OAuth client ID from Google Cloud Console |
| `GOOGLE_OAUTH_CLIENT_SECRET` | OAuth client secret |
| `GOOGLE_OAUTH_REDIRECT_URI` | Must match a URI registered in the Google Console exactly |
| `SESSION_SECRET` | Reserved. Sessions are opaque database tokens, not signed, so this is not currently used to sign anything |
| `BOOTSTRAP_ADMIN_EMAIL` | This email becomes Admin on first sign-in, only while zero admins exist |
| `SQLITE_DB_PATH` | Path to `app.db` |
| `TINYFLUX_DB_PATH` | Path to `metrics.tinyflux` |
| `LXD_ENDPOINT` | Unix socket path or HTTPS remote |
| `LXD_VERIFY_CERT` | TLS verification for a remote LXD endpoint |
| `COLLECTOR_POLL_INTERVAL_SECONDS` | How often the collector polls LXD, default 10 |
| `METRICS_RETENTION_DAYS` | How long compacted, 5-minute, history is kept, default 30 |
| `COLLECTOR_RETENTION_INTERVAL_SECONDS` | How often a retention pass runs, default 3600, hourly. Lower it temporarily to observe a real pass without waiting an hour |
| `BACKEND_HOST` / `BACKEND_PORT` | What the API binds to |
| `PUBLIC_API_BASE_URL` | Baked into the dashboard JS bundle at build time. Changing it requires `npm run build` again, not just a restart |
| `DASHBOARD_PORT` | What the dashboard dev or preview server binds to |
| `DASHBOARD_BASE_URL` | Where the OAuth callback sends the browser. Also the only origin the API's CORS allows |