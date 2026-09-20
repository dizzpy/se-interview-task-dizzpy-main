import { describeError, post } from "../lib/api";
import { escapeHtml } from "../lib/format";
import { containerId } from "../lib/route";
import type { ExecResult } from "../lib/types";

const mount = document.querySelector<HTMLElement>("[data-terminal]");
const id = containerId();

// mirrors backend/app/services/terminal_policy.py, so a rejection is not where a user first learns the rules
const ALLOWED = "ls cat pwd whoami ps df free uname uptime echo env id hostname";

function line(className: string, text: string): string {
  return `<div class="term-line ${className}">${escapeHtml(text)}</div>`;
}

function append(html: string) {
  const output = mount!.querySelector<HTMLElement>("[data-term-output]")!;
  output.insertAdjacentHTML("beforeend", html);
  output.scrollTop = output.scrollHeight;
}

function renderResult(result: ExecResult) {
  if (result.stdout) append(line("term-out", result.stdout.replace(/\n$/, "")));
  if (result.stderr) append(line("term-err", result.stderr.replace(/\n$/, "")));

  // a non-zero exit is the command's own answer and not an app failure, so it is reported and not styled as an error
  const status = result.exit_code === 0 ? "term-meta" : "term-warn";
  append(line(status, `exit ${result.exit_code}`));
}

async function run(command: string) {
  const input = mount!.querySelector<HTMLTextAreaElement>("[data-term-input]")!;
  const button = mount!.querySelector<HTMLButtonElement>("[data-term-run]")!;

  append(line("term-cmd", `$ ${command}`));
  input.value = "";
  button.disabled = true;

  try {
    renderResult(await post<ExecResult>(`/containers/${id}/exec`, { command }));
  } catch (error) {
    // the backend explains exactly why a command was refused, so that reason is shown verbatim instead of "failed"
    append(line("term-err", describeError(error)));
  } finally {
    button.disabled = false;
    input.focus();
  }
}

function render() {
  mount!.innerHTML = `
    <div class="term-output mono" data-term-output>${line("term-meta", `allowed: ${ALLOWED}`)}</div>
    <form class="term-form" data-term-form>
      <textarea
        class="mono"
        rows="2"
        spellcheck="false"
        autocomplete="off"
        placeholder="ls -la /"
        data-term-input
      ></textarea>
      <div class="term-actions">
        <span class="field-hint">Ctrl+Enter to run</span>
        <button class="btn btn-primary" type="submit" data-term-run>Run</button>
      </div>
    </form>`;

  const form = mount!.querySelector<HTMLFormElement>("[data-term-form]")!;
  const input = mount!.querySelector<HTMLTextAreaElement>("[data-term-input]")!;

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const command = input.value.trim();
    if (command !== "") run(command);
  });

  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
}

if (mount !== null && id !== null) render();
