import { api, describeError, get, patch } from "../lib/api";
import { formatMb, parseUtc, relativeTime, statusClass } from "../lib/format";
import { containerId } from "../lib/route";
import { requireUser } from "../lib/session";
import { errorState, onRetry } from "../lib/states";
import type { Container } from "../lib/types";

const id = containerId();

const nameEl = document.querySelector<HTMLElement>("[data-detail-name]");
const statusEl = document.querySelector<HTMLElement>("[data-detail-status]");
const errorEl = document.querySelector<HTMLElement>("[data-detail-error]");
const factsEl = document.querySelector<HTMLElement>("[data-facts]");
const lifecycleEl = document.querySelector<HTMLElement>("[data-lifecycle]");
const lifecycleError = document.querySelector<HTMLElement>("[data-lifecycle-error]");
const limitsForm = document.querySelector<HTMLFormElement>("[data-limits]");
const limitsError = document.querySelector<HTMLElement>("[data-limits-error]");

let container: Container | null = null;

function showInline(element: HTMLElement | null, message: string | null) {
  if (element === null) return;

  element.textContent = message ?? "";
  element.classList.toggle("hidden", message === null);
}

function fact(label: string, value: string): string {
  return `<dt>${label}</dt><dd class="mono">${value}</dd>`;
}

function paint(next: Container) {
  container = next;

  if (nameEl !== null) nameEl.textContent = next.name;
  if (statusEl !== null) {
    statusEl.textContent = next.metrics?.status ?? "unknown";
    statusEl.className = `badge ${statusClass(next.metrics?.status)}`;
  }

  if (factsEl !== null) {
    const created = parseUtc(next.created_at);
    factsEl.innerHTML = [
      fact("LXD UUID", next.lxd_uuid),
      fact("Image", next.image),
      fact("Storage pool", next.storage_pool),
      fact("Network", next.network),
      fact("Processes", String(next.metrics?.procs ?? "—")),
      fact("Memory in use", formatMb(next.metrics?.mem_used_mb)),
      fact("Last sample", relativeTime(next.collected_at)),
      fact("Created", created === null ? "—" : created.toISOString().replace("T", " ").slice(0, 19)),
    ].join("");
  }

  // the inputs are only refilled when the user is not mid-edit, otherwise a refresh would discard their typing
  if (limitsForm !== null && document.activeElement?.closest("[data-limits]") === null) {
    (limitsForm.elements.namedItem("ram_mb") as HTMLInputElement).value = String(next.limits.ram_mb);
    (limitsForm.elements.namedItem("cpu_cores") as HTMLInputElement).value = String(
      next.limits.cpu_cores,
    );
    (limitsForm.elements.namedItem("disk_gb") as HTMLInputElement).value = String(
      next.limits.disk_gb,
    );
  }
}

async function reload() {
  paint(await get<Container>(`/containers/${id}`));
}

function busy(disabled: boolean) {
  lifecycleEl
    ?.querySelectorAll<HTMLButtonElement>("button")
    .forEach((button) => (button.disabled = disabled));
}

function wireLifecycle() {
  lifecycleEl?.addEventListener("click", async (event) => {
    const button = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-action]");
    if (button === null) return;

    showInline(lifecycleError, null);
    busy(true);
    try {
      await patch(`/containers/${id}`, { action: button.dataset.action });
      await reload();
    } catch (error) {
      showInline(lifecycleError, describeError(error));
    } finally {
      busy(false);
    }
  });
}

function wireLimits() {
  limitsForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    showInline(limitsError, null);

    const data = new FormData(limitsForm);
    const limits = {
      ram_mb: Number(data.get("ram_mb")),
      cpu_cores: Number(data.get("cpu_cores")),
      disk_gb: Number(data.get("disk_gb")),
    };

    const submit = limitsForm.querySelector<HTMLButtonElement>("[type=submit]")!;
    submit.disabled = true;
    try {
      await patch(`/containers/${id}`, { limits });
      await reload();
      showInline(limitsError, null);
    } catch (error) {
      showInline(limitsError, describeError(error));
    } finally {
      submit.disabled = false;
    }
  });
}

// a native confirm() cannot be styled or read by a screenshot, and the name has to be typed to arm the button
function wireDelete() {
  const modal = document.querySelector<HTMLElement>("[data-modal]");
  const input = document.querySelector<HTMLInputElement>("[data-delete-input]");
  const confirm = document.querySelector<HTMLButtonElement>("[data-delete-confirm]");
  const deleteError = document.querySelector<HTMLElement>("[data-delete-error]");
  if (modal === null || input === null || confirm === null) return;

  function close() {
    modal!.classList.add("hidden");
    input!.value = "";
    confirm!.disabled = true;
    showInline(deleteError, null);
  }

  document.querySelector("[data-delete-open]")?.addEventListener("click", () => {
    modal.classList.remove("hidden");
    input.focus();
  });

  document.querySelector("[data-delete-cancel]")?.addEventListener("click", close);
  modal.addEventListener("click", (event) => {
    if (event.target === modal) close();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !modal.classList.contains("hidden")) close();
  });

  input.addEventListener("input", () => {
    confirm.disabled = input.value.trim() !== container?.name;
  });

  confirm.addEventListener("click", async () => {
    confirm.disabled = true;
    try {
      await api(`/containers/${id}?confirm=true`, { method: "DELETE" });
      window.location.replace("/");
    } catch (error) {
      showInline(deleteError, describeError(error));
      confirm.disabled = false;
    }
  });
}

async function boot() {
  const user = await requireUser();
  if (user === null) return;

  if (id === null) {
    if (errorEl !== null) errorEl.innerHTML = errorState("no container id in the url");
    return;
  }

  try {
    await reload();
  } catch (error) {
    if (errorEl !== null) {
      errorEl.innerHTML = errorState(describeError(error));
      onRetry(errorEl, () => window.location.reload());
    }
    return;
  }

  // lifecycle, limits and delete are admin only, a container user gets read-only metrics, history and the terminal
  if (user.role !== "admin") return;

  document
    .querySelectorAll<HTMLElement>("[data-admin-panel]")
    .forEach((panel) => panel.classList.remove("hidden"));

  wireLifecycle();
  wireLimits();
  wireDelete();
}

boot();
