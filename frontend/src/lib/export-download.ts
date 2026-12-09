// Pure helpers for the website ZIP export action (no DOM, so they can be tested).

export function exportErrorText(status: number | null, code: string | null, fallback: string): string {
  if (code === "no_release") return "No website release is live yet, so there is nothing to export.";
  if (status === 409) return `${fallback} The live release could not be matched safely, so nothing was exported. Refresh the page and try again.`;
  if (status === 413) return "The website is too large to export (the limit is 5 MB).";
  // The per-business limit has its own code; any other 429 is the general per-IP limit.
  if (status === 429 && code === "export_rate_limited") return "You have reached the export limit (5 per hour). Please try again later.";
  if (status === 429) return "Too many requests. Please wait a minute and try again.";
  if (status === 503) return "Export is not available in this environment: there is no stored release to package.";
  if (status === 404) return "The server has no business with this address.";
  return `${fallback} Nothing was downloaded.`;
}

export function filenameFromDisposition(header: string | null, fallback: string): string {
  const m = header ? /filename="([A-Za-z0-9._-]{1,100})"/.exec(header) : null;
  return m ? m[1] : fallback;
}
