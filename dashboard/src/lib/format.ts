// the api mixes two timestamp shapes: tz-aware isoformat from python, and naive utc from sqlite's datetime('now')
export function parseUtc(value: string | null | undefined): Date | null {
  if (!value) return null;

  const normalised = /[Zz]|[+-]\d{2}:?\d{2}$/.test(value)
    ? value.replace(" ", "T")
    : value.replace(" ", "T") + "Z";

  const parsed = new Date(normalised);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

export function secondsSince(value: string | null | undefined, now = Date.now()): number | null {
  const parsed = parseUtc(value);
  return parsed === null ? null : (now - parsed.getTime()) / 1000;
}

// coarse on purpose, a metrics age only has to answer "is this current" and not "how current to the second"
export function relativeTime(value: string | null | undefined, now = Date.now()): string {
  const seconds = secondsSince(value, now);
  if (seconds === null) return "never";
  if (seconds < 60) return `${Math.max(Math.round(seconds), 0)}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

// limits are binary throughout the backend, so 1024 MB reads as 1.0 GB and never as 1.02 GB
export function formatMb(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value < 1024) return `${Math.round(value)} MB`;
  return `${(value / 1024).toFixed(1)} GB`;
}

export function formatBytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";

  const units = ["B", "KB", "MB", "GB", "TB"];
  let scaled = value;
  let unit = 0;
  while (scaled >= 1024 && unit < units.length - 1) {
    scaled /= 1024;
    unit += 1;
  }

  return `${unit === 0 ? scaled : scaled.toFixed(1)} ${units[unit]}`;
}

export function formatPercent(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${value.toFixed(1)}%`;
}

export function ratio(used: number | null | undefined, limit: number | null | undefined): number | null {
  if (!used || !limit || limit <= 0) return null;
  return (used / limit) * 100;
}

// the two thresholds the palette defines, amber past three quarters and red past nine tenths
export function utilisationClass(percent: number | null): string {
  if (percent === null) return "";
  if (percent >= 90) return "is-error";
  if (percent >= 75) return "is-warn";
  return "";
}

// lxd's status strings map onto the four state colours, anything unrecognised falls back to idle grey
export function statusClass(status: string | null | undefined): string {
  switch ((status ?? "").toLowerCase()) {
    case "running":
      return "badge-ok";
    case "frozen":
      return "badge-warn";
    case "error":
      return "badge-error";
    default:
      return "";
  }
}

export function escapeHtml(value: unknown): string {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (character) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[character]!,
  );
}
