import { describe, expect, it } from "vitest";

import nextConfig from "../../../next.config";
import { effectiveHeader } from "@/test/effectiveHeaders";
import { metadata } from "./layout";

/**
 * #1588: /join/{token} carries a credential in its path. Both layers — the
 * response headers and the document <meta> — must keep it out of `Referer`
 * and out of search indexes, and must not widen to other routes.
 *
 * #3243: the page renders the Turnstile widget (email sign-up form), which
 * needs the page's origin as referrer. `strict-origin` sends the origin alone,
 * never the path the token is in.
 */
describe("/join referrer + indexing policy (#1588)", () => {
  it("serves /join/* with strict-origin and noindex response headers", async () => {
    const rules = await nextConfig.headers?.();

    expect(rules).toContainEqual({
      source: "/join/:path*",
      headers: [
        { key: "Referrer-Policy", value: "strict-origin" },
        { key: "X-Robots-Tag", value: "noindex, nofollow" },
      ],
    });
  });

  it("scopes the header rules to the token-bearing routes only", async () => {
    const rules = (await nextConfig.headers?.()) ?? [];

    // #1678 adds /password (reset / set-up links carry a token too), #1734
    // /signup (the email sign-up link), #2786 /link (the provider link
    // confirmation), #2761 /email (the announcement unsubscribe link), #3243
    // /password/forgot (the Turnstile widget; after its section, last wins).
    expect(rules.map((rule) => rule.source)).toEqual([
      "/signup/:path*",
      "/link/:path*",
      "/join/:path*",
      "/password/:path*",
      "/password/forgot",
      "/email/:path*",
    ]);
  });

  it("sends the origin alone from the invite page, never the token path", async () => {
    expect(await effectiveHeader("/join/some-token", "Referrer-Policy")).toBe(
      "strict-origin",
    );
    expect(await effectiveHeader("/join/some-token", "X-Robots-Tag")).toBe(
      "noindex, nofollow",
    );
  });

  it.each([
    "/signup/verify",
    "/link/confirm",
    "/password/reset",
    "/password/setup",
    "/email/unsubscribe",
  ])("keeps no-referrer on the token-only page %s", async (pathname) => {
    expect(await effectiveHeader(pathname, "Referrer-Policy")).toBe(
      "no-referrer",
    );
  });

  it.each(["/login", "/invite/some-token"])(
    "sets no Referrer-Policy on the widget page %s (the browser default sends the origin)",
    async (pathname) => {
      expect(
        await effectiveHeader(pathname, "Referrer-Policy"),
      ).toBeUndefined();
    },
  );

  it("repeats both as document metadata for proxies that overwrite headers", () => {
    expect(metadata.referrer).toBe("strict-origin");
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });
});
