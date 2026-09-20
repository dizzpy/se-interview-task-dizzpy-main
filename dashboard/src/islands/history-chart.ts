import uPlot from "uplot";
import "uplot/dist/uPlot.min.css";

import { describeError, get } from "../lib/api";
import { containerId } from "../lib/route";
import { emptyState, errorState, onRetry } from "../lib/states";
import type { History } from "../lib/types";

const mount = document.querySelector<HTMLElement>("[data-history]");
const rangeGroup = document.querySelector<HTMLElement>("[data-range]");

const id = containerId();

let range = "1h";
let plots: uPlot[] = [];

// the chart is drawn on canvas, so the palette has to be read out of css rather than inherited
function token(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

type ChartSpec = {
  title: string;
  field: "cpu_pct" | "mem_used_mb";
  stroke: string;
  format: (value: number | null) => string;
};

function specs(): ChartSpec[] {
  return [
    {
      title: "CPU",
      field: "cpu_pct",
      stroke: token("--accent"),
      format: (value) => (value === null ? "—" : `${value.toFixed(1)}%`),
    },
    {
      title: "Memory",
      field: "mem_used_mb",
      stroke: token("--ok"),
      format: (value) => (value === null ? "—" : `${Math.round(value)} MB`),
    },
  ];
}

function options(spec: ChartSpec, width: number): uPlot.Options {
  const grid = { stroke: token("--line"), width: 1 };
  const axisStyle = {
    stroke: token("--fg-2"),
    grid,
    ticks: grid,
    font: `11px ${token("--font-mono")}`,
  };

  return {
    width,
    height: 150,
    // one shared cursor key would need a sync group, and the two charts already share an x range by construction
    cursor: { y: false, points: { size: 5 } },
    legend: { show: false },
    scales: { x: { time: true } },
    series: [
      { label: "time" },
      {
        label: spec.title,
        stroke: spec.stroke,
        width: 1.5,
        fill: `${spec.stroke}22`,
        points: { show: false },
        value: (_plot, value) => spec.format(value),
      },
    ],
    axes: [axisStyle, { ...axisStyle, size: 52 }],
  };
}

function render(history: History) {
  destroy();

  if (history.points.length === 0) {
    mount!.innerHTML = emptyState(
      "No samples yet",
      `Nothing was collected for this container in the last ${history.range}. The collector writes a point every 10 seconds.`,
    );
    return;
  }

  const times = history.points.map((point) => Math.round(Date.parse(point.time) / 1000));

  mount!.innerHTML = specs()
    .map(
      (spec) =>
        `<figure class="chart"><figcaption>${spec.title}</figcaption><div data-chart="${spec.field}"></div></figure>`,
    )
    .join("");

  plots = specs().map((spec) => {
    const host = mount!.querySelector<HTMLElement>(`[data-chart="${spec.field}"]`)!;
    const values = history.points.map((point) => point[spec.field]);
    return new uPlot(options(spec, host.clientWidth), [times, values], host);
  });
}

function destroy() {
  plots.forEach((plot) => plot.destroy());
  plots = [];
}

async function load() {
  mount!.innerHTML = `<div class="chart-loading"><span class="skeleton"></span><span class="skeleton"></span></div>`;

  try {
    render(await get<History>(`/containers/${id}/history?range=${range}`));
  } catch (error) {
    destroy();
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

// the charts are canvas, so a width change needs an explicit resize rather than css doing it for us
function watchResize() {
  let pending: number | undefined;
  window.addEventListener("resize", () => {
    window.clearTimeout(pending);
    pending = window.setTimeout(() => {
      plots.forEach((plot) => plot.setSize({ width: plot.root.parentElement!.clientWidth, height: 150 }));
    }, 150);
  });
}

if (mount !== null && id !== null) {
  wireRange();
  watchResize();
  load();
}
