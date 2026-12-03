/**
 * Client error record (#3084).
 *
 * The route error boundaries (`app/(authenticated)/error.tsx` and
 * `app/global-error.tsx`) call `recordClientError` once for each error they
 * catch. The app has no client error sink, so the browser console is the only
 * destination: one `console.error` entry per error, carrying the message, the
 * stack when the thrown value has one, the digest (the server-side reference
 * of an error that came from the server) and the route's pathname. Nothing of
 * the query string or of the page's content is recorded, and the token of an
 * invitation or join link is replaced in the pathname: a user may paste the
 * entry into a public report.
 */

export type ClientErrorBoundary = "segment" | "global";

export interface ClientErrorRecord {
  boundary: ClientErrorBoundary;
  message: string;
  digest?: string;
  stack?: string;
  path: string;
}

/** The prefix of the console entry, so the entry can be found in a log. */
export const CLIENT_ERROR_LOG_PREFIX = "[client-error]";

// An error object is recorded once even when the boundary's effect runs again
// for the same value (a development double render, a re-render of the page).
const recorded = new WeakSet<object>();

/** The digest Next.js attaches to an error that came from the server. */
export function errorDigest(error: unknown): string | undefined {
  if (error && typeof error === "object" && "digest" in error) {
    const digest = (error as { digest?: unknown }).digest;
    if (typeof digest === "string" && digest.length > 0) return digest;
  }
  return undefined;
}

function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (typeof error === "string") return error;
  // Any other thrown value may hold anything: record its kind only.
  return `non-Error value (${error === null ? "null" : typeof error})`;
}

// Routes whose path segment is a one-time token (`app/invite/[token]`,
// `app/join/[token]`).
const TOKEN_ROUTE = /^\/(invite|join)\/[^/]+/;

/** `pathname` with the token of an invitation or join link replaced. */
export function maskedPath(pathname: string): string {
  return pathname.replace(TOKEN_ROUTE, "/$1/[token]");
}

function currentPath(): string {
  try {
    return typeof window === "undefined"
      ? ""
      : maskedPath(window.location.pathname);
  } catch {
    return "";
  }
}

/** Build the record for `error` without writing it anywhere. */
export function clientErrorRecord(
  error: unknown,
  boundary: ClientErrorBoundary,
): ClientErrorRecord {
  const record: ClientErrorRecord = {
    boundary,
    message: errorMessage(error),
    path: currentPath(),
  };
  const digest = errorDigest(error);
  if (digest) record.digest = digest;
  if (error instanceof Error && typeof error.stack === "string") {
    record.stack = error.stack;
  }
  return record;
}

/** Write one console entry for `error`; an error object is written once. */
export function recordClientError(
  error: unknown,
  boundary: ClientErrorBoundary,
): void {
  if (error !== null && typeof error === "object") {
    if (recorded.has(error)) return;
    recorded.add(error);
  }
  console.error(CLIENT_ERROR_LOG_PREFIX, clientErrorRecord(error, boundary));
}
