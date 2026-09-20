// the detail page is one static file serving every container, so the id lives in the query string
export function containerId(): number | null {
  const raw = new URLSearchParams(window.location.search).get("id");
  if (raw === null) return null;

  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
}

export function containerHref(id: number): string {
  return `/containers/detail/?id=${id}`;
}
