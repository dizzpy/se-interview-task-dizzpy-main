import { API_BASE, post } from "../lib/api";
import { requireUser } from "../lib/session";

// admin-only links ship hidden and are revealed here, so a container user never sees a nav item they cannot use
function reveal(role: string) {
  if (role !== "admin") return;
  document
    .querySelectorAll<HTMLElement>("[data-admin-only]")
    .forEach((element) => element.classList.remove("hidden"));
}

function wireSignOut() {
  const button = document.querySelector<HTMLButtonElement>("[data-signout]");
  if (button === null) return;

  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await post("/auth/logout");
    } finally {
      // the cookie is gone either way, so the browser leaves for the sign-in page regardless of the response
      window.location.replace("/signin");
    }
  });
}

async function start() {
  const identity = document.querySelector<HTMLElement>("[data-session-identity]");
  const user = await requireUser();
  if (user === null) return;

  reveal(user.role);
  if (identity !== null) {
    identity.textContent = `${user.name ?? user.email} · ${user.role}`;
  }

  document.body.dataset.role = user.role;
  wireSignOut();
}

start().catch(() => {
  const identity = document.querySelector<HTMLElement>("[data-session-identity]");
  if (identity !== null) identity.textContent = `api unreachable at ${API_BASE}`;
});
