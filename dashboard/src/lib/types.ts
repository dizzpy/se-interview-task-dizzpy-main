export type Limits = {
  ram_mb: number;
  cpu_cores: number;
  disk_gb: number;
};

// what the collector writes into metrics_latest, null until the collector has seen the container once
export type Snapshot = {
  cpu_pct: number;
  mem_used_mb: number;
  mem_limit_mb: number;
  disk_used_mb: number;
  disk_limit_mb: number;
  rx_bytes: number;
  tx_bytes: number;
  procs: number;
  state_code: number;
  status: string;
};

export type Container = {
  id: number;
  lxd_uuid: string;
  name: string;
  owner_user_id: number | null;
  description: string | null;
  limits: Limits;
  image: string;
  storage_pool: string;
  network: string;
  created_at: string;
  metrics?: Snapshot | null;
  collected_at?: string | null;
  stale?: boolean | null;
};

export type HistoryPoint = {
  time: string;
  cpu_pct: number | null;
  mem_used_mb: number | null;
  mem_limit_mb: number | null;
  disk_used_mb: number | null;
  disk_limit_mb: number | null;
  rx_bytes: number | null;
  tx_bytes: number | null;
  procs: number | null;
  state_code: number | null;
};

export type History = {
  container_id: number;
  range: string;
  resolution: string;
  limit: number;
  points: HistoryPoint[];
};

export type StoragePool = {
  name: string;
  driver: string;
  total_gb: number;
  used_gb: number;
  free_gb: number;
};

export type Image = {
  aliases: string[];
  fingerprint: string;
  description: string | null;
};

export type Capacity = {
  memory: { total_mb: number; used_mb: number; free_mb: number };
  cpu: { total_cores: number; architecture: string | null };
  storage_pools: StoragePool[];
  network_bridges: string[];
  images: Image[];
};

export type User = {
  id: number;
  email: string;
  name: string | null;
  role: "admin" | "user";
  status: "invited" | "active" | "revoked";
  quota: Limits;
  allocated?: Limits;
  created_at: string;
};

export type AccessGrant = {
  user_id: number;
  email: string;
  granted_at: string;
  granted_by: number | null;
};

export type Consumption = {
  samples: number;
  from?: string;
  to?: string;
  cpu_pct_avg?: number;
  cpu_pct_max?: number;
  mem_used_mb_avg?: number;
  mem_used_mb_max?: number;
  disk_used_mb_max?: number;
  rx_bytes?: number;
  tx_bytes?: number;
};

export type Usage = {
  range: string;
  resolution: string;
  host: { capacity: Limits; allocated: Limits; available: Limits };
  users: {
    user_id: number;
    email: string;
    role: string;
    status: string;
    quota: Limits;
    allocated: Limits;
    remaining: Limits;
    quota_enforced: boolean;
  }[];
  containers: {
    container_id: number;
    name: string;
    owner_user_id: number | null;
    allocated: Limits;
    consumption: Consumption;
  }[];
};

export type ExecResult = {
  container_id: number;
  argv: string[];
  exit_code: number;
  stdout: string;
  stderr: string;
};
