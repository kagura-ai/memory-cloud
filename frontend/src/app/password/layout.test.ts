import { describe, expect, it } from "vitest";

import nextConfig from "../../../next.config";
import { effectiveHeader } from "@/test/effectiveHeaders";
import { metadata as forgotMetadata } from "./forgot/layout";
import { metadata } from "./layout";

/**
 * #1678: /password/reset and /password/setup carry a one-time token in the
 * query string. Keep it out of `Referer` and out of search indexes, at the
 * response-header and the document level (same policy as /join, #1588).
 *
 * #3243: /password/forgot carries no token and renders the Turnstile widget,
 * which needs the page's origin as referrer: `strict-origin` there only.
 */
describe("/password referrer + indexing policy (#1678)", () => {
  it("serves /password/* with no-referrer and noindex response headers", async () => {
    const rules = await nextConfig.headers?.();

    expect(rules).toContainEqual({
      source: "/password/:path*",
      headers: [
        { key: "Referrer-Policy", value: "no-referrer" },
        { key: "X-Robots-Tag", value: "noindex, nofollow" },
      ],
    });
  });

  it("repeats both as document metadata", () => {
    expect(metadata.referrer).toBe("no-referrer");
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });

  it.each([
    "/password/reset",
    "/password/setup",
    "/password",
    "/password/other",
  ])("keeps no-referrer on the token page %s", async (pathname) => {
    expect(await effectiveHeader(pathname, "Referrer-Policy")).toBe(
      "no-referrer",
    );
    expect(await effectiveHeader(pathname, "X-Robots-Tag")).toBe(
      "noindex, nofollow",
    );
  });
});

describe("/password/forgot referrer policy for the Turnstile widget (#3243)", () => {
  it("sends strict-origin, and still noindex", async () => {
    expect(await effectiveHeader("/password/forgot", "Referrer-Policy")).toBe(
      "strict-origin",
    );
    expect(await effectiveHeader("/password/forgot", "X-Robots-Tag")).toBe(
      "noindex, nofollow",
    );
  });

  it("places its entry after the section's, because the last match wins", async () => {
    const sources = ((await nextConfig.headers?.()) ?? []).map(
      (rule) => rule.source,
    );

    expect(sources.indexOf("/password/forgot")).toBeGreaterThan(
      sources.indexOf("/password/:path*"),
    );
  });

  it("matches that one page only", async () => {
    expect(
      await effectiveHeader("/password/forgot/more", "Referrer-Policy"),
    ).toBe("no-referrer");
    expect(
      await effectiveHeader("/password/forgotten", "Referrer-Policy"),
    ).toBe("no-referrer");
  });

  it("repeats both as document metadata of the page's own layout", () => {
    expect(forgotMetadata.referrer).toBe("strict-origin");
    expect(forgotMetadata.robots).toEqual({ index: false, follow: false });
  });
});
