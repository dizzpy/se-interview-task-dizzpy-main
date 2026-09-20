import { describeError, get, post } from "../lib/api";
import { escapeHtml, formatMb } from "../lib/format";
import { containerHref } from "../lib/route";
import { requireUser, type Me } from "../lib/session";
import { emptyState, errorState, onRetry } from "../lib/states";
import type { Capacity, Container, Limits, User } from "../lib/types";

const mount = document.querySelector<HTMLElement>("[data-create-form]");

// lxd's own naming rule, mirrored from backend/app/services/container_spec.py as a convenience check only
const NAME_RE = /^[a-zA-Z][a-zA-Z0-9-]{0,61}[a-zA-Z0-9]$|^[a-zA-Z]$/;

// ram moves in 64 MB steps so the slider is draggable across thousands of megabytes
const RAM_STEP = 64;

const SLIDERS = [
  { name: "ram_mb", label: "Memory", unit: "MB", step: RAM_STEP, start: 512 },
  { name: "cpu_cores", label: "CPU cores", unit: "cores", step: 1, start: 1 },
  { name: "disk_gb", label: "Disk", unit: "GB", step: 1, start: 1 },
] as const;

type Dimension = (typeof SLIDERS)[number]["name"];

let capacity: Capacity | null = null;
let owners: User[] = [];
let me: Me | null = null;

const ZERO: Limits = { ram_mb: 0, cpu_cores: 0, disk_gb: 0 };

// the container is charged to its owner, so an admin creating for someone else spends that user's budget
function selectedOwner(): User | undefined {
  const value = mount!.querySelector<HTMLSelectElement>("[name=owner_user_id]")?.value;
  const id = value === undefined ? me!.id : Number(value);
  return owners.find((owner) => owner.id === id);
}

// admins are quota-exempt in the backend, so their sliders are bounded by the host alone
function isExempt(owner: User | undefined): boolean {
  return owner === undefined || owner.role === "admin";
}

function remainingFor(owner: User | undefined): Limits {
  if (owner === undefined) return ZERO;

  const allocated = owner.allocated ?? ZERO;
  return {
    ram_mb: owner.quota.ram_mb - allocated.ram_mb,
    cpu_cores: owner.quota.cpu_cores - allocated.cpu_cores,
    disk_gb: owner.quota.disk_gb - allocated.disk_gb,
  };
}

function ceiling(hostFree: number, quotaLeft: number, exempt: boolean): number {
  return exempt ? hostFree : Math.min(hostFree, quotaLeft);
}

function snap(value: number, step: number): number {
  return Math.max(Math.floor(value / step) * step, 0);
}

function selectedPool() {
  const name = mount!.querySelector<HTMLSelectElement>("[name=storage_pool]")?.value;
  return capacity!.storage_pools.find((pool) => pool.name === name) ?? capacity!.storage_pools[0];
}

// a slider must never offer a value the server would refuse, so every bound is the tighter of host and quota
function bounds(): Record<Dimension, number> {
  const owner = selectedOwner();
  const exempt = isExempt(owner);
  const left = remainingFor(owner);
  const pool = selectedPool();

  return {
    ram_mb: snap(ceiling(capacity!.memory.free_mb, left.ram_mb, exempt), RAM_STEP),
    cpu_cores: ceiling(capacity!.cpu.total_cores, left.cpu_cores, exempt),
    disk_gb: ceiling(pool ? pool.free_gb : 0, left.disk_gb, exempt),
  };
}

function boundHint(max: number, step: number, unit: string): string {
  return max >= step ? `min ${step} ${unit} · max ${max} ${unit}` : `no headroom left in ${unit}`;
}

function slider(spec: (typeof SLIDERS)[number], max: number): string {
  const usable = max >= spec.step;
  const value = usable ? Math.min(Math.max(spec.start, spec.step), max) : spec.step;

  return `<label class="field slider-field">
    <span class="field-label">${escapeHtml(spec.label)}</span>
    <div class="slider-row">
      <input type="range" name="${spec.name}" min="${spec.step}" max="${Math.max(max, spec.step)}"
        step="${spec.step}" value="${value}" ${usable ? "" : "disabled"}
        data-slider data-unit="${spec.unit}" />
      <output class="num" data-output="${spec.name}">${value} ${spec.unit}</output>
    </div>
    <span class="field-hint" data-bound="${spec.name}">${boundHint(max, spec.step, spec.unit)}</span>
  </label>`;
}

// the local test image carries no alias, so the fingerprint is the value and the description is only the label
function imageOptions(): string {
  return capacity!.images
    .map((image) => {
      const label = image.description ?? image.aliases[0] ?? "unnamed image";
      return `<option value="${image.fingerprint}">${escapeHtml(label)} — ${image.fingerprint.slice(0, 12)}…</option>`;
    })
    .join("");
}

function ownerOptions(): string {
  return owners
    .map(
      (owner) =>
        `<option value="${owner.id}" ${owner.id === me!.id ? "selected" : ""}>${escapeHtml(owner.email)} (${owner.role})</option>`,
    )
    .join("");
}

function quotaNote(): string {
  const owner = selectedOwner();
  if (isExempt(owner)) return "Admins are not metered, so these bounds come from the host alone.";

  const left = remainingFor(owner);
  return `Remaining quota for ${owner!.email}: ${formatMb(left.ram_mb)} memory, ${left.cpu_cores} cores, ${left.disk_gb} GB disk.`;
}

function render() {
  const max = bounds();

  mount!.innerHTML = `<form class="panel-body create-body" data-form>
    <div class="create-columns">
      <div>
        <label class="field">
          <span class="field-label">Name</span>
          <input type="text" name="name" autocomplete="off" spellcheck="false" required />
          <span class="field-hint">Letters, digits and dashes. Must start with a letter.</span>
        </label>

        <label class="field">
          <span class="field-label">Description <span class="field-hint">optional</span></span>
          <input type="text" name="description" autocomplete="off" />
        </label>

        <label class="field">
          <span class="field-label">Owner</span>
          <select name="owner_user_id">${ownerOptions()}</select>
          <span class="field-hint">The container is charged against this user's quota.</span>
        </label>

        <label class="field">
          <span class="field-label">Image</span>
          <select name="image" required>${imageOptions()}</select>
          <span class="field-hint mono" data-fingerprint></span>
        </label>

        <label class="field">
          <span class="field-label">Storage pool</span>
          <select name="storage_pool">${capacity!.storage_pools
            .map(
              (pool) =>
                `<option value="${escapeHtml(pool.name)}">${escapeHtml(pool.name)} (${pool.driver}, ${pool.free_gb} GB free)</option>`,
            )
            .join("")}</select>
        </label>

        <label class="field">
          <span class="field-label">Network</span>
          <select name="network">${capacity!.network_bridges
            .map((bridge) => `<option value="${escapeHtml(bridge)}">${escapeHtml(bridge)}</option>`)
            .join("")}</select>
        </label>
      </div>

      <div>
        ${SLIDERS.map((spec) => slider(spec, max[spec.name])).join("")}
        <p class="field-hint" data-quota-note>${escapeHtml(quotaNote())}</p>
      </div>
    </div>

    <div class="create-actions">
      <button class="btn btn-primary" type="submit" disabled>Create container</button>
      <span class="field-hint">The container starts stopped. Start it from its detail page.</span>
    </div>
    <p class="form-error hidden" data-form-error></p>
  </form>`;

  wire();
}

function outputs() {
  mount!.querySelectorAll<HTMLInputElement>("[data-slider]").forEach((input) => {
    const output = mount!.querySelector<HTMLOutputElement>(`[data-output="${input.name}"]`)!;
    output.textContent = `${input.value} ${input.dataset.unit}`;
  });
}

function validate() {
  const form = mount!.querySelector<HTMLFormElement>("[data-form]")!;
  const name = (form.elements.namedItem("name") as HTMLInputElement).value.trim();
  const max = bounds();

  const usable = SLIDERS.every((spec) => max[spec.name] >= spec.step);
  form.querySelector<HTMLButtonElement>("[type=submit]")!.disabled =
    !usable || !NAME_RE.test(name) || name.length > 63;
}

function showFingerprint() {
  const select = mount!.querySelector<HTMLSelectElement>("[name=image]")!;
  mount!.querySelector<HTMLElement>("[data-fingerprint]")!.textContent = select.value;
}

// changing the owner or the pool moves the ceilings, so every slider is re-bounded rather than left stale
function rebindSliders() {
  const max = bounds();

  for (const spec of SLIDERS) {
    const input = mount!.querySelector<HTMLInputElement>(`[name="${spec.name}"]`)!;
    const hint = mount!.querySelector<HTMLElement>(`[data-bound="${spec.name}"]`)!;
    const ceilingValue = max[spec.name];

    input.max = String(Math.max(ceilingValue, spec.step));
    input.disabled = ceilingValue < spec.step;
    if (Number(input.value) > ceilingValue) {
      input.value = String(Math.max(ceilingValue, spec.step));
    }
    hint.textContent = boundHint(ceilingValue, spec.step, spec.unit);
  }

  mount!.querySelector<HTMLElement>("[data-quota-note]")!.textContent = quotaNote();
  outputs();
  validate();
}

async function submit(form: HTMLFormElement) {
  const error = mount!.querySelector<HTMLElement>("[data-form-error]")!;
  const button = form.querySelector<HTMLButtonElement>("[type=submit]")!;
  const data = new FormData(form);

  const body = {
    name: String(data.get("name")).trim(),
    description: String(data.get("description") ?? "").trim() || null,
    owner_user_id: Number(data.get("owner_user_id")),
    image: data.get("image"),
    storage_pool: data.get("storage_pool"),
    network: data.get("network"),
    ram_mb: Number(data.get("ram_mb")),
    cpu_cores: Number(data.get("cpu_cores")),
    disk_gb: Number(data.get("disk_gb")),
  };

  error.classList.add("hidden");
  button.disabled = true;
  button.textContent = "Creating…";

  try {
    const created = await post<Container>("/containers", body);
    window.location.assign(containerHref(created.id));
  } catch (failure) {
    error.textContent = describeError(failure);
    error.classList.remove("hidden");
    button.disabled = false;
    button.textContent = "Create container";
  }
}

function wire() {
  const form = mount!.querySelector<HTMLFormElement>("[data-form]")!;

  form.addEventListener("input", (event) => {
    if ((event.target as HTMLElement).matches("[data-slider]")) outputs();
    validate();
  });

  form.querySelector("[name=image]")?.addEventListener("change", showFingerprint);
  form.querySelector("[name=owner_user_id]")?.addEventListener("change", rebindSliders);
  form.querySelector("[name=storage_pool]")?.addEventListener("change", rebindSliders);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submit(form);
  });

  showFingerprint();
  outputs();
  validate();
}

async function load() {
  mount!.innerHTML = `<div class="panel-body"><span class="skeleton" style="height:220px"></span></div>`;

  try {
    const [hostCapacity, users] = await Promise.all([
      get<Capacity>("/host/capacity"),
      get<User[]>("/users"),
    ]);

    capacity = hostCapacity;
    // a revoked account cannot own a container, the api refuses it, so it is never offered here either
    owners = users.filter((user) => user.status !== "revoked");
    render();
  } catch (error) {
    // lxd being down is the usual cause here, and without it there are no honest bounds to draw
    mount!.innerHTML = errorState(describeError(error));
    onRetry(mount!, load);
  }
}

async function boot() {
  const user = await requireUser();
  if (user === null) return;

  // creating is admin only, so someone who typed the url directly is told why rather than shown a form that 403s
  if (user.role !== "admin") {
    mount!.innerHTML = emptyState(
      "Administrators only",
      "Only an administrator can create containers. Ask one to create a container and grant you access to it.",
      `<a class="btn" href="/">Back to containers</a>`,
    );
    return;
  }

  me = user;
  load();
}

if (mount !== null) boot();
