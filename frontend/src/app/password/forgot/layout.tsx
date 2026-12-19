import type { Metadata } from "next";

/**
 * Layout for `/password/forgot` (#3243).
 *
 * The page carries no token and renders the Turnstile widget, whose challenge
 * frame learns the page's hostname from its referrer. It therefore sends the
 * origin alone (`strict-origin`) where the rest of `/password`
 * (`../layout.tsx`: the reset and set-up links) sends no referrer at all.
 * `next.config.ts` sets the same two values as response headers; these <meta>
 * tags are the backstop for proxies that overwrite them.
 */
export const metadata: Metadata = {
  referrer: "strict-origin",
  robots: { index: false, follow: false },
};

export default function PasswordForgotLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return children;
}
