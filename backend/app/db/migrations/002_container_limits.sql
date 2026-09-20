-- allocated limits live in sqlite so the sprint 4 quota check can run in one transaction without asking lxd
ALTER TABLE containers ADD COLUMN ram_mb INTEGER NOT NULL DEFAULT 0;
ALTER TABLE containers ADD COLUMN cpu_cores INTEGER NOT NULL DEFAULT 0;
ALTER TABLE containers ADD COLUMN disk_gb INTEGER NOT NULL DEFAULT 0;

-- recorded so a container can be rebuilt and so the detail view does not have to call lxd for static facts
ALTER TABLE containers ADD COLUMN image TEXT;
ALTER TABLE containers ADD COLUMN storage_pool TEXT;
ALTER TABLE containers ADD COLUMN network TEXT;

-- the visible-containers query filters on these two on every request
CREATE INDEX idx_containers_owner ON containers(owner_user_id, deleted_at);
CREATE INDEX idx_container_access_user ON container_access(user_id);
