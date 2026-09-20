import { describeError, get } from "../lib/api";
import {
  formatBytes,
  formatMb,
  formatPercent,
  ratio,
  relativeTime,
  secondsSince,
  statusClass,
  utilisationClass,
} from "../lib/format";
import { containerHref } from "../lib/route";
import { requireUser } from "../lib/session";
import { errorState, emptyState, onRetry, skeletonTable } from "../lib/states";
import type { Container } from "../lib/types";

// matched to the collector's interval, polling faster would only ever re-read the same snapshot row
const POLL_INTERVAL_MS = 10_000;

// the backend uses the same threshold to flag a snapshot stale, so the banner agrees with the api
const STALE_AFTER_SECONDS = 30;

const HEADERS = ["Container", "Status", "CPU", "Memory", "Disk", "Network", "Updated"];

const mount = document.querySelector<HTMLElement>("[data-container-list]");

let rows = new Map<number, ReturnType<typeof buildRow>>();
let timer: number | undefined;
let role = "user";

function meter(percent: number | null): string {
  const width = percent === null ? 0 : Math.min(percent, 100);
  return `<span class="meter ${utilisationClass(percent)}"><span class="meter-fill" style="width:${width}%"></span></span>`;
}

// a container adopted from outside this app carries no limits, so a zero means unbounded and not a limit of zero
function limit(value: number, format: (value: number) => string): string {
  return value > 0 ? ` / ${format(value)}` : " / no limit";
}

// each row is built once and then repainted in place, so a poll does not tear down the dom the user is reading
function buildRow() {
  const tr = document.createElement("tr");
  tr.innerHTML = `
    <td>
      <a class="mono row-name"></a>
      <span class="row-sub"></span>
    </td>
    <td><span class="badge" data-cell="status"></span></td>
    <td class="num" data-cell="cpu"></td>
    <td class="cell-usage"><span class="num" data-cell="memory"></span>${meter(null)}</td>
    <td class="cell-usage"><span class="num" data-cell="disk"></span>${meter(null)}</td>
    <td class="num" data-cell="network"></td>
    <td class="num" data-cell="updated"></td>`;

  const name = tr.querySelector<HTMLAnchorElement>(".row-name")!;
  const sub = tr.querySelector<HTMLElement>(".row-sub")!;
  const cell = (key: string) => tr.querySelector<HTMLElement>(`[data-cell="${key}"]`)!;
  const meters = tr.querySelectorAll<HTMLElement>(".meter");

  const status = cell("status");
  const cpu = cell("cpu");
  const memory = cell("memory");
  const disk = cell("disk");
  const network = cell("network");
  const updated = cell("updated");

  function paintMeter(index: number, percent: number | null) {
    const element = meters[index]!;
    element.className = `meter ${utilisationClass(percent)}`;
    element.firstElementChild!.setAttribute(
      "style",
      `width:${percent === null ? 0 : Math.min(percent, 100)}%`,
    );
  }

  function paint(next: Container) {
    const snapshot = next.metrics ?? null;

    name.textContent = next.name;
    name.href = containerHref(next.id);
    sub.textContent = next.description ?? "";

    status.textContent = snapshot?.status ?? "unknown";
    status.className = `badge ${statusClass(snapshot?.status)}`;

    const cpuPercent = snapshot ? snapshot.cpu_pct : null;
    cpu.textContent = `${formatPercent(cpuPercent)}${limit(next.limits.cpu_cores, (value) => `${value}c`)}`;
    cpu.className = `num ${utilisationClass(cpuPercent)}`;

    const memoryPercent = ratio(snapshot?.mem_used_mb, next.limits.ram_mb);
    memory.textContent = `${snapshot ? formatMb(snapshot.mem_used_mb) : "—"}${limit(next.limits.ram_mb, formatMb)}`;
    paintMeter(0, memoryPercent);

    const diskPercent = ratio(snapshot?.disk_used_mb, next.limits.disk_gb * 1024);
    disk.textContent = `${snapshot ? formatMb(snapshot.disk_used_mb) : "—"}${limit(next.limits.disk_gb, (value) => `${value} GB`)}`;
    paintMeter(1, diskPercent);

    network.textContent = snapshot
      ? `${formatBytes(snapshot.rx_bytes)} / ${formatBytes(snapshot.tx_bytes)}`
      : "—";

    updated.textContent = relativeTime(next.collected_at);
    updated.className = `num ${isStale(next) ? "is-warn" : "is-muted"}`;
  }

  return { tr, paint };
}

function isStale(container: Container): boolean {
  if (container.stale) return true;

  const age = secondsSince(container.collected_at);
  return age === null || age > STALE_AFTER_SECONDS;
}

// one strip for the whole table rather than a warning per row, the usual cause is the collector itself stopping
function paintStrip(containers: Container[]) {
  const strip = mount!.querySelector<HTMLElement>("[data-strip]");
  if (strip === null) return;

  const stale = containers.filter(isStale);
  if (stale.length === 0) {
    strip.className = "hidden";
    return;
  }

  // the newest of the stale timestamps, so the strip states the most recent update it can honestly claim
  const newest = stale
    .map((container) => container.collected_at)
    .filter((at): at is string => Boolean(at))
    .sort()
    .at(-1);

  const age = relativeTime(newest);
  strip.className = "strip";
  strip.textContent =
    stale.length === containers.length
      ? `Metrics stale, last update ${age}. Is the collector running?`
      : `Metrics stale for ${stale.length} of ${containers.length} containers, last update ${age}.`;
}

function paintTable(containers: Container[]) {
  const tbody = mount!.querySelector<HTMLTableSectionElement>("tbody");
  if (tbody === null) return;

  const seen = new Set<number>();
  for (const container of containers) {
    let row = rows.get(container.id);
    if (row === undefined) {
      row = buildRow();
      rows.set(container.id, row);
      tbody.appendChild(row.tr);
    }
    row.paint(container);
    seen.add(container.id);
  }

  // a container deleted since the last poll has to leave the table, its row would otherwise sit there forever
  for (const [id, row] of rows) {
    if (!seen.has(id)) {
      row.tr.remove();
      rows.delete(id);
    }
  }
}

function renderTableShell() {
  const head = HEADERS.map(
    (label, index) => `<th class="${index >= 2 ? "num" : ""}">${label}</th>`,
  ).join("");

  mount!.innerHTML = `<div class="hidden" data-strip></div>
    <div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody></tbody></table></div>`;
  rows = new Map();
}

function render(containers: Container[]) {
  if (containers.length === 0) {
    rows = new Map();
    mount!.innerHTML = emptyState(
      "No containers yet",
      role === "admin"
        ? "Nothing is running on this host. Create a container to get started."
        : "No containers have been assigned to you yet. Ask an administrator for access.",
      role === "admin" ? `<a class="btn btn-primary" href="/create">Create a container</a>` : "",
    );
    return;
  }

  if (mount!.querySelector("tbody") === null) renderTableShell();
  paintTable(containers);
  paintStrip(containers);
}

async function load() {
  try {
    render(await get<Container[]>("/containers"));
  } catch (error) {
    // a failed poll replaces the table, showing values that stopped being refreshed would be worse than saying so
    stop();
    mount!.innerHTML = errorState(describeError(error));
    onRetry(mount!, () => {
      mount!.innerHTML = skeletonTable(HEADERS);
      start();
    });
  }
}

function start() {
  load();
  timer = window.setInterval(load, POLL_INTERVAL_MS);
}

function stop() {
  if (timer !== undefined) window.clearInterval(timer);
  timer = undefined;
}

// a hidden tab does not need fresh numbers, and this app's whole claim is that it is gentle on the host
function watchVisibility() {
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      stop();
    } else if (timer === undefined) {
      start();
    }
  });
}

// the role decides what the empty state offers, so it is resolved before the first render rather than after
async function boot() {
  const user = await requireUser();
  if (user === null) return;

  role = user.role;
  mount!.innerHTML = skeletonTable(HEADERS);
  start();
  watchVisibility();
}

if (mount !== null) boot();
