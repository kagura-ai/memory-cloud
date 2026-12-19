import type { NextConfig } from "next";

// `output: "standalone"` is only meaningful for production builds (next build);
// in dev mode (next dev) Next.js 16 + Turbopack tries to read static
// `build-manifest.json` files that the standalone path expects but the
// dev pipeline never writes — every request then 500s with ENOENT
// (`.next/dev/server/app/page/build-manifest.json`). Gate it on NODE_ENV so
// dev keeps Turbopack's incremental pipeline and prod still emits the
// standalone bundle for Docker.
const nextConfig: NextConfig = {
  ...(process.env.NODE_ENV === "production" ? { output: "standalone" } : {}),
  // WSL2 dev trap: when a Windows browser reaches the dev server via the
  // WSL IP (localhost forwarding broken in NAT mode), Next blocks the
  // cross-origin /_next asset requests from the unlisted origin and the
  // page silently never hydrates (no buttons, no API calls). Opt in per
  // environment with a comma-separated hostname list; dev-only knob.
  ...(process.env.NEXT_DEV_ALLOWED_ORIGINS
    ? { allowedDevOrigins: process.env.NEXT_DEV_ALLOWED_ORIGINS.split(",") }
    : {}),
  reactStrictMode: true,
  // #1588: /join/{token} carries a one-time beta invite token in its path
  // (#1581). `no-referrer` keeps that URL out of the Referer header on every
  // request the page makes (preview fetch, OAuth navigation, its own assets),
  // so the token cannot reach a proxy access log through a second field; the
  // invite URL must never be indexed either. app/join/layout.tsx repeats both
  // as <meta> for deployments whose proxy overwrites response headers.
  //
  // #3243: the pages that render the Turnstile widget (/join/{token} with the
  // email sign-up form, /password/forgot) send `strict-origin` instead. The
  // widget's challenge frame learns the page's hostname from its referrer;
  // `strict-origin` sends the origin alone, never the path or the query, so
  // the tokens stay out of Referer all the same. When two entries match a
  // path and set the same key, the LAST one wins (Next.js "Header Overriding
  // Behavior"): the entry of a widget page comes after its section's.
  async headers() {
    return [
      {
        // #1734: /signup/verify carries a one-time account-creation token in
        // the query string; no referrer, noindex (app/signup/layout.tsx).
        source: "/signup/:path*",
        headers: [
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
      {
        // #2786: /link/confirm carries a one-time provider link token in the
        // query string; no referrer, noindex (app/link/layout.tsx).
        source: "/link/:path*",
        headers: [
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
      {
        // #3243: the page renders the Turnstile widget (see above).
        source: "/join/:path*",
        headers: [
          { key: "Referrer-Policy", value: "strict-origin" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
      {
        // #1678: /password/reset and /password/setup carry a one-time token in
        // the query string; no referrer, noindex (app/password/layout.tsx).
        source: "/password/:path*",
        headers: [
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
      {
        // #3243: /password/forgot carries no token and renders the Turnstile
        // widget. After "/password/:path*" so that this value is the one sent
        // (app/password/forgot/layout.tsx).
        source: "/password/forgot",
        headers: [
          { key: "Referrer-Policy", value: "strict-origin" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
      {
        // #2761: /email/unsubscribe#<token> — the announcement unsubscribe
        // link; same policy as /password (app/email/layout.tsx).
        source: "/email/:path*",
        headers: [
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
    ];
  },
};

export default nextConfig;
