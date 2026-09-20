import { escapeHtml } from "./format";

type Options = {
  title: string;
  message: string;
  confirmLabel: string;
  danger?: boolean;
};

// a promise-returning dialog so a caller reads like `if (await confirmAction(...))` without native confirm()
export function confirmAction(options: Options): Promise<boolean> {
  return new Promise((resolve) => {
    const backdrop = document.createElement("div");
    backdrop.className = "modal-backdrop";
    backdrop.innerHTML = `<div class="modal panel" role="dialog" aria-modal="true">
      <div class="panel-head"><h2>${escapeHtml(options.title)}</h2></div>
      <div class="panel-body">
        <p class="field-hint">${escapeHtml(options.message)}</p>
        <div class="btn-row" style="margin-top:16px">
          <button class="btn ${options.danger ? "btn-danger" : "btn-primary"}" type="button" data-yes>
            ${escapeHtml(options.confirmLabel)}
          </button>
          <button class="btn" type="button" data-no>Cancel</button>
        </div>
      </div>
    </div>`;

    function settle(answer: boolean) {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
      resolve(answer);
    }

    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") settle(false);
    }

    backdrop.querySelector("[data-yes]")!.addEventListener("click", () => settle(true));
    backdrop.querySelector("[data-no]")!.addEventListener("click", () => settle(false));
    backdrop.addEventListener("click", (event) => {
      if (event.target === backdrop) settle(false);
    });
    document.addEventListener("keydown", onKey);

    document.body.appendChild(backdrop);
    backdrop.querySelector<HTMLButtonElement>("[data-yes]")!.focus();
  });
}
