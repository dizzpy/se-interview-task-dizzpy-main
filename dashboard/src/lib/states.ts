import { escapeHtml } from "./format";

// a skeleton keeps the table's real shape on screen while the first request is in flight, a spinner does not
export function skeletonTable(headers: string[], rows = 3): string {
  const head = headers.map((label) => `<th>${escapeHtml(label)}</th>`).join("");
  const cell = `<td><span class="skeleton" style="width:70%"></span></td>`;
  const body = Array.from({ length: rows }, () => `<tr>${cell.repeat(headers.length)}</tr>`).join("");

  return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

// an empty result is a normal outcome, so it says what to do next rather than leaving a blank panel
export function emptyState(title: string, message: string, action = ""): string {
  return `<div class="state">
    <h2>${escapeHtml(title)}</h2>
    <p>${escapeHtml(message)}</p>
    ${action}
  </div>`;
}

// the retry button is part of the state itself, the caller only has to wire [data-retry]
export function errorState(message: string): string {
  return `<div class="state state-error">
    <h2>Could not load this view</h2>
    <p>${escapeHtml(message)}</p>
    <button class="btn" type="button" data-retry>Retry</button>
  </div>`;
}

export function onRetry(mount: HTMLElement, handler: () => void): void {
  mount.querySelector<HTMLButtonElement>("[data-retry]")?.addEventListener("click", handler);
}
