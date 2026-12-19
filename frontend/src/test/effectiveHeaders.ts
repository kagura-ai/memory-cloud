import { getPathMatch } from "next/dist/shared/lib/router/utils/path-match";

import nextConfig from "../../next.config";

/**
 * The value `next.config.ts` `headers()` sends for `key` on `pathname`.
 *
 * Next.js applies every entry whose `source` matches, in order, and a later
 * entry overwrites the same key of an earlier one ("Header Overriding
 * Behavior" in the `headers` reference; `resHeaders[key] = value` in
 * `resolve-routes`). The sources are matched with Next's own path matcher.
 */
export async function effectiveHeader(
  pathname: string,
  key: string,
): Promise<string | undefined> {
  const rules = (await nextConfig.headers?.()) ?? [];
  let value: string | undefined;
  for (const rule of rules) {
    if (!getPathMatch(rule.source)(pathname)) continue;
    for (const header of rule.headers) {
      if (header.key.toLowerCase() === key.toLowerCase()) value = header.value;
    }
  }
  return value;
}
