import { del, describeError, get, patch, post } from "../lib/api";
import { confirmAction } from "../lib/confirm";
import { escapeHtml, formatMb } from "../lib/format";
import { requireUser } from "../lib/session";
import { emptyState, errorState, onRetry, skeletonTable } from "../lib/states";
import type { AccessGrant, Container, User } from "../lib/types";

const usersPanel = document.querySelector<HTMLElement>("[data-users]");
const accessPanel = document.querySelector<HTMLElement>("[data-access]");
const inviteForm = document.querySelector<HTMLFormElement>("[data-invite]");
const inviteError = document.querySelector<HTMLElement>("[data-invite-error]");

const HEADERS = ["User", "Role", "Status", "Memory", "CPU", "Disk", ""];

let users: User[] = [];
let containers: Container[] = [];

function statusBadge(status: string): string {
  const tone = status === "active" ? "badge-ok" : status === "invited" ? "badge-warn" : "badge-error";
  return `<span class="badge ${tone}">${escapeHtml(status)}</span>`;
}

// allocated beside quota, and an exempt admin shows an infinity so their stored zero does not read as a limit
function quotaCell(
  allocated: number,
  quota: number,
  exempt: boolean,
  format: (value: number) => string,
): string {
  const denominator = exempt ? "∞" : format(quota);
  return `<span class="num">${format(allocated)} <span class="is-muted">/ ${denominator}</span></span>`;
}

function row(user: User): string {
  const allocated = user.allocated ?? { ram_mb: 0, cpu_cores: 0, disk_gb: 0 };
  const exempt = user.role === "admin";

  return `<tr data-user="${user.id}">
    <td>
      <span class="row-name mono">${escapeHtml(user.email)}</span>
      <span class="row-sub">${escapeHtml(user.name ?? "")}</span>
    </td>
    <td><span class="badge">${escapeHtml(user.role)}</span></td>
    <td>${statusBadge(user.status)}</td>
    <td class="num">${quotaCell(allocated.ram_mb, user.quota.ram_mb, exempt, formatMb)}</td>
    <td class="num">${quotaCell(allocated.cpu_cores, user.quota.cpu_cores, exempt, (value) => String(value))}</td>
    <td class="num">${quotaCell(allocated.disk_gb, user.quota.disk_gb, exempt, (value) => `${value} GB`)}</td>
    <td class="num">
      <button class="btn" type="button" data-edit="${user.id}">Edit</button>
      ${user.status === "revoked" ? "" : `<button class="btn btn-danger" type="button" data-revoke="${user.id}">Revoke</button>`}
    </td>
  </tr>`;
}

// the editor is a second row under the user rather than inputs in every cell, so the table stays readable at rest
function editorRow(user: User): string {
  return `<tr class="editor-row" data-editor="${user.id}">
    <td colspan="7">
      <form class="editor-form" data-edit-form="${user.id}">
        <label class="field">
          <span class="field-label">Role</span>
          <select name="role">
            <option value="user" ${user.role === "user" ? "selected" : ""}>user</option>
            <option value="admin" ${user.role === "admin" ? "selected" : ""}>admin</option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">Status</span>
          <select name="status">
            <option value="active" ${user.status !== "revoked" ? "selected" : ""}>active</option>
            <option value="revoked" ${user.status === "revoked" ? "selected" : ""}>revoked</option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">Memory (MB)</span>
          <input type="number" name="quota_ram_mb" min="0" step="1" value="${user.quota.ram_mb}" />
        </label>
        <label class="field">
          <span class="field-label">CPU (cores)</span>
          <input type="number" name="quota_cpu_cores" min="0" step="1" value="${user.quota.cpu_cores}" />
        </label>
        <label class="field">
          <span class="field-label">Disk (GB)</span>
          <input type="number" name="quota_disk_gb" min="0" step="1" value="${user.quota.disk_gb}" />
        </label>
        <div class="editor-actions">
          <button class="btn btn-primary" type="submit">Save</button>
          <button class="btn" type="button" data-cancel="${user.id}">Cancel</button>
        </div>
        <p class="form-error hidden" data-edit-error="${user.id}"></p>
      </form>
    </td>
  </tr>`;
}

function renderUsers() {
  const head = HEADERS.map(
    (label, index) => `<th class="${index >= 3 ? "num" : ""}">${label}</th>`,
  ).join("");

  usersPanel!.innerHTML = `<div class="panel-head"><h2>All users</h2></div>
    <p class="form-error hidden" data-users-error></p>
    <div class="table-wrap"><table><thead><tr>${head}</tr></thead>
    <tbody>${users.map(row).join("")}</tbody></table></div>`;
}

function showUsersError(message: string) {
  const element = usersPanel!.querySelector<HTMLElement>("[data-users-error]");
  if (element === null) return;

  element.textContent = message;
  element.classList.remove("hidden");
}

function toggleEditor(id: number) {
  const existing = usersPanel!.querySelector(`[data-editor="${id}"]`);
  if (existing !== null) {
    existing.remove();
    return;
  }

  const user = users.find((candidate) => candidate.id === id);
  const anchor = usersPanel!.querySelector(`[data-user="${id}"]`);
  if (user === undefined || anchor === null) return;

  anchor.insertAdjacentHTML("afterend", editorRow(user));
}

async function saveUser(id: number, form: HTMLFormElement) {
  const error = usersPanel!.querySelector<HTMLElement>(`[data-edit-error="${id}"]`)!;
  const data = new FormData(form);
  const current = users.find((candidate) => candidate.id === id);

  const body: Record<string, unknown> = {
    role: data.get("role"),
    quota_ram_mb: Number(data.get("quota_ram_mb")),
    quota_cpu_cores: Number(data.get("quota_cpu_cores")),
    quota_disk_gb: Number(data.get("quota_disk_gb")),
  };

  // status is only sent when it changed, a no-op would activate an invited user who has not signed in yet
  if (data.get("status") !== current?.status) body.status = data.get("status");

  error.classList.add("hidden");
  try {
    await patch(`/users/${id}`, body);
    await loadUsers();
  } catch (failure) {
    // demoting the last admin comes back as a 409, which is the one refusal an admin is most likely to hit
    error.textContent = describeError(failure);
    error.classList.remove("hidden");
  }
}

async function revokeUser(id: number) {
  const user = users.find((candidate) => candidate.id === id);
  if (user === undefined) return;

  const confirmed = await confirmAction({
    title: "Revoke this user?",
    message: `${user.email} loses access immediately. Their containers are not deleted.`,
    confirmLabel: "Revoke access",
    danger: true,
  });
  if (!confirmed) return;

  try {
    await patch(`/users/${id}`, { status: "revoked" });
    await loadUsers();
  } catch (error) {
    showUsersError(describeError(error));
  }
}

function wireUsers() {
  usersPanel!.addEventListener("click", (event) => {
    const target = event.target as HTMLElement;
    const edit = target.closest<HTMLButtonElement>("[data-edit]");
    const cancel = target.closest<HTMLButtonElement>("[data-cancel]");
    const revoke = target.closest<HTMLButtonElement>("[data-revoke]");

    if (edit !== null) toggleEditor(Number(edit.dataset.edit));
    if (cancel !== null) toggleEditor(Number(cancel.dataset.cancel));
    if (revoke !== null) revokeUser(Number(revoke.dataset.revoke));
  });

  usersPanel!.addEventListener("submit", (event) => {
    const form = (event.target as HTMLElement).closest<HTMLFormElement>("[data-edit-form]");
    if (form === null) return;

    event.preventDefault();
    saveUser(Number(form.dataset.editForm), form);
  });
}

async function loadUsers() {
  users = await get<User[]>("/users");
  renderUsers();
}

function grantableUsers(): User[] {
  return users.filter((user) => user.status !== "revoked");
}

function renderAccess() {
  if (containers.length === 0) {
    accessPanel!.innerHTML = emptyState(
      "No containers to share",
      "Create a container first, then come back to grant a user access to it.",
    );
    return;
  }

  accessPanel!.innerHTML = `<form class="access-form" data-grant>
      <label class="field">
        <span class="field-label">Container</span>
        <select name="container_id">${containers
          .map((container) => `<option value="${container.id}">${escapeHtml(container.name)}</option>`)
          .join("")}</select>
      </label>
      <label class="field">
        <span class="field-label">User</span>
        <select name="user_id">${grantableUsers()
          .map((user) => `<option value="${user.id}">${escapeHtml(user.email)}</option>`)
          .join("")}</select>
      </label>
      <button class="btn btn-primary" type="submit">Grant access</button>
    </form>
    <p class="form-error hidden" data-grant-error></p>
    <div data-grants></div>`;

  accessPanel!.querySelector("[name=container_id]")?.addEventListener("change", loadGrants);
  accessPanel!.querySelector("[data-grant]")?.addEventListener("submit", grant);
  loadGrants();
}

function selectedContainerId(): number {
  return Number(accessPanel!.querySelector<HTMLSelectElement>("[name=container_id]")!.value);
}

async function loadGrants() {
  const list = accessPanel!.querySelector<HTMLElement>("[data-grants]")!;
  const id = selectedContainerId();

  try {
    const grants = await get<AccessGrant[]>(`/containers/${id}/access`);

    list.innerHTML =
      grants.length === 0
        ? `<p class="field-hint">Only the owner can reach this container right now.</p>`
        : `<ul class="grant-list">${grants
            .map(
              (entry) =>
                `<li><span class="mono">${escapeHtml(entry.email)}</span>
                 <button class="btn btn-danger" type="button" data-revoke-access="${entry.user_id}">Revoke</button></li>`,
            )
            .join("")}</ul>`;

    list.querySelectorAll<HTMLButtonElement>("[data-revoke-access]").forEach((button) => {
      button.addEventListener("click", () => revokeAccess(id, Number(button.dataset.revokeAccess)));
    });
  } catch (error) {
    list.innerHTML = `<p class="form-error">${escapeHtml(describeError(error))}</p>`;
  }
}

async function grant(event: Event) {
  event.preventDefault();

  const error = accessPanel!.querySelector<HTMLElement>("[data-grant-error]")!;
  const userId = Number(accessPanel!.querySelector<HTMLSelectElement>("[name=user_id]")!.value);

  error.classList.add("hidden");
  try {
    await post(`/containers/${selectedContainerId()}/access`, { user_id: userId });
    await loadGrants();
  } catch (failure) {
    error.textContent = describeError(failure);
    error.classList.remove("hidden");
  }
}

async function revokeAccess(containerId: number, userId: number) {
  const confirmed = await confirmAction({
    title: "Revoke container access?",
    message: "The user stops seeing this container immediately.",
    confirmLabel: "Revoke",
    danger: true,
  });
  if (!confirmed) return;

  try {
    await del(`/containers/${containerId}/access/${userId}`);
    await loadGrants();
  } catch (error) {
    const element = accessPanel!.querySelector<HTMLElement>("[data-grant-error]")!;
    element.textContent = describeError(error);
    element.classList.remove("hidden");
  }
}

function wireInvite() {
  inviteForm?.addEventListener("submit", async (event) => {
    event.preventDefault();

    const data = new FormData(inviteForm);
    const button = inviteForm.querySelector<HTMLButtonElement>("[type=submit]")!;

    inviteError?.classList.add("hidden");
    button.disabled = true;
    try {
      await post("/users/invite", {
        email: String(data.get("email")).trim(),
        quota_ram_mb: Number(data.get("quota_ram_mb")),
        quota_cpu_cores: Number(data.get("quota_cpu_cores")),
        quota_disk_gb: Number(data.get("quota_disk_gb")),
      });
      inviteForm.reset();
      await loadUsers();
      renderAccess();
    } catch (error) {
      if (inviteError !== null) {
        inviteError.textContent = describeError(error);
        inviteError.classList.remove("hidden");
      }
    } finally {
      button.disabled = false;
    }
  });
}

async function boot() {
  const user = await requireUser();
  if (user === null || usersPanel === null || accessPanel === null) return;

  usersPanel.innerHTML = skeletonTable(HEADERS);

  try {
    [users, containers] = await Promise.all([get<User[]>("/users"), get<Container[]>("/containers")]);
  } catch (error) {
    usersPanel.innerHTML = errorState(describeError(error));
    onRetry(usersPanel, () => window.location.reload());
    return;
  }

  renderUsers();
  wireUsers();
  wireInvite();
  renderAccess();
}

boot();
