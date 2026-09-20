import { describeError, get } from "../lib/api";
import { escapeHtml, formatBytes, formatMb, utilisationClass } from "../lib/format";
import { requireUser } from "../lib/session";
import { emptyState, errorState, onRetry } from "../lib/states";
import type { Usage } from "../lib/types";

const mount = document.querySelector<HTMLElement>("[data-usage]");
const rangeGroup = document.querySelector<HTMLElement>("[data-range]");

let range = "1h";

type Dimension = {
  key: "ram_mb" | "cpu_cores" | "disk_gb";
  label: string;
  format: (value: number) => string;
};

const DIMENSIONS: Dimension[] = [
  { key: "ram_mb", label: "Memory", format: formatMb },
  { key: "cpu_cores", label: "CPU cores", format: (value) => String(value) },
  { key: "disk_gb", label: "Disk", format: (value) => `${value} GB` },
];

function bar(percent: number): string {
  const width = Math.min(Math.max(percent, 0), 100);
  return `<span class="meter meter-tall ${utilisationClass(percent)}"><span class="meter-fill" style="width:${width}%"></span></span>`;
}

// the host panel answers one question, how much of this box is already promised away
function hostPanel(usage: Usage): string {
  const cards = DIMENSIONS.map((dimension) => {
    const total = usage.host.capacity[dimension.key];
    const allocated = usage.host.allocated[dimension.key];
    const percent = total > 0 ? (allocated / total) * 100 : 0;

    return `<div class="stat">
      <span class="stat-label">${dimension.label}</span>
      <span class="stat-value num">${dimension.format(allocated)}</span>
      <span class="stat-sub num">of ${dimension.format(total)} · ${percent.toFixed(0)}% allocated</span>
      ${bar(percent)}
    </div>`;
  }).join("");

  return `<section class="panel">
    <div class="panel-head"><h2>Host</h2><span class="field-hint">Read live from LXD</span></div>
    <div class="panel-body"><div class="stat-row">${cards}</div></div>
  </section>`;
}

function usersPanel(usage: Usage): string {
  const rows = usage.users
    .map((user) => {
      const cells = DIMENSIONS.map((dimension) => {
        const quota = user.quota[dimension.key];
        const allocated = user.allocated[dimension.key];
        const percent = quota > 0 ? (allocated / quota) * 100 : 0;

        // an exempt admin has no meaningful denominator, so it shows the allocation and no bar at all
        return `<td class="num">
          ${dimension.format(allocated)}
          <span class="is-muted">/ ${user.quota_enforced ? dimension.format(quota) : "∞"}</span>
          ${user.quota_enforced ? bar(percent) : ""}
        </td>`;
      }).join("");

      return `<tr>
        <td><span class="row-name mono">${escapeHtml(user.email)}</span>
            <span class="row-sub">${escapeHtml(user.role)} · ${escapeHtml(user.status)}</span></td>
        ${cells}
      </tr>`;
    })
    .join("");

  return `<section class="panel">
    <div class="panel-head"><h2>Per user</h2><span class="field-hint">Allocated against quota</span></div>
    <div class="table-wrap"><table>
      <thead><tr><th>User</th>${DIMENSIONS.map((dimension) => `<th class="num">${dimension.label}</th>`).join("")}</tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
  </section>`;
}

// consumption comes from tinyflux and is unrelated to the allocation columns, so it is a separate table
function containersPanel(usage: Usage): string {
  if (usage.containers.length === 0) {
    return `<section class="panel">${emptyState(
      "Nothing to account for",
      "No containers exist yet, so there is no consumption to report.",
    )}</section>`;
  }

  const rows = usage.containers
    .map((container) => {
      const measured = container.consumption;
      if (measured.samples === 0) {
        return `<tr>
          <td><span class="row-name mono">${escapeHtml(container.name)}</span></td>
          <td class="num is-muted" colspan="5">no samples in this window</td>
        </tr>`;
      }

      const cpuAvg = measured.cpu_pct_avg ?? 0;
      const memoryPercent =
        container.allocated.ram_mb > 0
          ? ((measured.mem_used_mb_max ?? 0) / container.allocated.ram_mb) * 100
          : 0;

      return `<tr>
        <td>
          <span class="row-name mono">${escapeHtml(container.name)}</span>
          <span class="row-sub">${measured.samples} samples</span>
        </td>
        <td class="num">${cpuAvg.toFixed(1)}%${bar(cpuAvg)}</td>
        <td class="num">${(measured.cpu_pct_max ?? 0).toFixed(1)}%</td>
        <td class="num">${formatMb(measured.mem_used_mb_avg)}${bar(memoryPercent)}</td>
        <td class="num">${formatMb(measured.mem_used_mb_max)}</td>
        <td class="num">${formatBytes(measured.rx_bytes)} / ${formatBytes(measured.tx_bytes)}</td>
      </tr>`;
    })
    .join("");

  return `<section class="panel">
    <div class="panel-head">
      <h2>Per container</h2>
      <span class="field-hint">Measured over the last ${escapeHtml(usage.range)} at ${escapeHtml(usage.resolution)} resolution</span>
    </div>
    <div class="table-wrap"><table>
      <thead><tr>
        <th>Container</th><th class="num">CPU avg</th><th class="num">CPU max</th>
        <th class="num">Memory avg</th><th class="num">Memory max</th><th class="num">RX / TX</th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
  </section>`;
}

async function load() {
  mount!.innerHTML = `<div class="panel panel-body"><span class="skeleton" style="height:200px"></span></div>`;

  try {
    const usage = await get<Usage>(`/usage?range=${range}`);
    mount!.innerHTML = `<div class="usage-stack">
      ${hostPanel(usage)}${usersPanel(usage)}${containersPanel(usage)}
    </div>`;
  } catch (error) {
    // /usage reads lxd for the host denominator, so lxd being down fails the whole page rather than inventing one
    mount!.innerHTML = errorState(describeError(error));
    onRetry(mount!, load);
  }
}

function wireRange() {
  rangeGroup?.addEventListener("click", (event) => {
    const button = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-range-key]");
    if (button === null || button.dataset.rangeKey === range) return;

    range = button.dataset.rangeKey!;
    rangeGroup
      .querySelectorAll<HTMLButtonElement>("[data-range-key]")
      .forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
    load();
  });
}

async function boot() {
  const user = await requireUser();
  if (user === null || mount === null) return;

  wireRange();
  load();
}

boot();
