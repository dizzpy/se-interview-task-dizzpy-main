-- users table, google_sub is null until first real sign-in
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    google_sub TEXT UNIQUE,
    email TEXT UNIQUE NOT NULL,
    name TEXT,
    picture TEXT,
    role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
    status TEXT NOT NULL CHECK(status IN ('invited', 'active', 'revoked')),
    quota_ram_mb INTEGER NOT NULL DEFAULT 0,
    quota_cpu_cores INTEGER NOT NULL DEFAULT 0,
    quota_disk_gb INTEGER NOT NULL DEFAULT 0,
    invited_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

-- opaque session tokens, deleting a row is what makes logout real
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    user_agent TEXT,
    ip TEXT
);

-- containers keyed on lxd_uuid so renames do not break the row
CREATE TABLE containers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lxd_uuid TEXT UNIQUE,
    lxd_name TEXT NOT NULL,
    owner_user_id INTEGER REFERENCES users(id),
    description TEXT,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);

-- which users can see which containers
CREATE TABLE container_access (
    container_id INTEGER NOT NULL REFERENCES containers(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    granted_at TEXT NOT NULL,
    granted_by INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (container_id, user_id)
);

-- every destructive or limit-changing action leaves a row here
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT,
    details_json TEXT,
    ts TEXT NOT NULL,
    ip TEXT
);

-- one row per container, overwritten every collector tick
CREATE TABLE metrics_latest (
    container_id INTEGER PRIMARY KEY REFERENCES containers(id),
    snapshot_json TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    stale INTEGER NOT NULL DEFAULT 0
);
