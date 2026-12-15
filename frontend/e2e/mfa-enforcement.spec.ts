import type { Page } from "@playwright/test";

import {
  test,
  expect,
  ADMIN_LOGIN_ID,
  ADMIN_PASSWORD,
  API_URL,
} from "./fixtures/admin-auth";

/**
 * REQUIRE_MFA_FOR_PASSWORD=all, in the browser (#3162).
 *
 * Runs against an API started with REQUIRE_MFA_FOR_PASSWORD=all (the CI step
 * restarts it), as the shared e2e admin, which has a password and no second
 * step (the passkey project removes the passkey it adds). It signs the admin
 * in with the password and enters it, so it never records a trace, and it
 * leaves the admin without a passkey again.
 *
 * Password sign-in; the set-up page shows; a passkey is added with the
 * virtual authenticator; Continue; sign out; password sign-in again, finished
 * with the passkey at the second step; the passkey is removed on the profile,
 * and the set-up page comes back with no navigation in between.
 *
 * Two things in this run are not the app's doing and are held still:
 *
 * - `next dev` compiles a route on its first request. Compiled while the test
 *   waits, /workspace/dashboard takes most of the 5 s an assertion has (and
 *   HMR reloads the open /login page meanwhile), so the routes are compiled
 *   before the browser opens, as warmup.setup.ts does for the authed project.
 * - Once it holds a passkey, the virtual authenticator answers the login
 *   page's passkey autofill request (conditional mediation) by itself, which a
 *   person only does by picking the passkey from the list. It then signs in
 *   with the passkey before the password is sent. User presence is switched
 *   off while the password form is filled in and back on for the second step.
 */
test.use({ trace: "off", locale: "en-US" });
// Only where the API was started for it (E2E_REQUIRE_MFA=1, the CI step), so
// a plain `npm run test:e2e` against an ordinary API does not fail here.
test.skip(
  process.env.E2E_REQUIRE_MFA !== "1",
  "needs an API started with REQUIRE_MFA_FOR_PASSWORD=all and E2E_REQUIRE_MFA=1",
);

const GATE = /set up a second sign-in step/i;

/** Every route the test opens, compiled once and in turn (no session needed). */
const ROUTES = ["/login", "/workspace/dashboard", "/profile"];

test.beforeAll(async ({ request }) => {
  for (const route of ROUTES) {
    const response = await request.get(route);
    expect(response.status(), `compile ${route}`).toBeLessThan(500);
  }
});

async function passwordSignIn(page: Page) {
  await page.goto("/login");
  const toggle = page.getByRole("button", { name: /sign in with password/i });
  const loginId = page.locator("#loginId");
  await expect(loginId.or(toggle)).toBeVisible();
  if (await toggle.isVisible()) await toggle.click();
  await loginId.fill(ADMIN_LOGIN_ID);
  await page.locator("#password").fill(ADMIN_PASSWORD);
  await page.getByRole("checkbox").first().check();
  await page.getByRole("button", { name: /^sign in$/i }).click();
}

test("password sign-in is held until a passkey is set up, then needs it", async ({
  page,
  context,
}) => {
  const cdp = await context.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  const device = await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2",
      transport: "internal",
      hasResidentKey: true,
      hasUserVerification: true,
      isUserVerified: true,
      automaticPresenceSimulation: true,
    },
  });
  // Whether the authenticator answers without a person: off while the
  // password form is on screen, so the autofill request is left unanswered.
  const presence = (enabled: boolean) =>
    cdp.send("WebAuthn.setAutomaticPresenceSimulation", {
      authenticatorId: device.authenticatorId,
      enabled,
    });
  try {
    const features = await (await context.request.get(API_URL + "/api/v1/system/info")).json();
    expect(
      features.features.require_mfa_for_password,
      "start the API with REQUIRE_MFA_FOR_PASSWORD=all",
    ).toBe(true);

    // 1. The password alone lands on the set-up page.
    await passwordSignIn(page);
    await expect(page.getByRole("heading", { name: GATE })).toBeVisible();
    const me = await (await context.request.get(API_URL + "/api/v1/auth/me")).json();
    expect(me.user.mfa_enrolment_required, "the e2e admin must start without a second step").toBe(
      true,
    );

    // 2. A passkey set up there clears it; Continue mounts the page.
    await page.locator("#passkey-password").fill(ADMIN_PASSWORD);
    await page.getByRole("button", { name: /add a passkey/i }).click();
    await expect(page.getByText("Platform passkey", { exact: true })).toBeVisible();
    const proceed = page.getByRole("button", { name: /^continue$/i });
    await expect(proceed).toBeEnabled();
    await proceed.click();
    await expect(page.getByRole("heading", { name: GATE })).toHaveCount(0);

    // 3. Sign out; the password now stops at the passkey step.
    await context.request.post(API_URL + "/api/v1/auth/logout?scope=all");
    await context.clearCookies();
    await presence(false);
    await passwordSignIn(page);
    const usePasskey = page.getByRole("button", { name: /use a passkey/i });
    await expect(usePasskey).toBeVisible();
    await presence(true);
    await usePasskey.click();
    await expect(page).toHaveURL(/\/workspace\//);
    await expect(page.getByRole("heading", { name: GATE })).toHaveCount(0);

    // 4. Removing the passkey brings the set-up page back on the same page.
    await page.goto("/profile");
    const card = page.locator("#profile-passkeys");
    await expect(card.getByText("Platform passkey", { exact: true })).toBeVisible();
    await page.locator("#passkey-password").fill(ADMIN_PASSWORD);
    await card.getByRole("button", { name: /remove/i }).click();
    await expect(page.getByRole("heading", { name: GATE })).toBeVisible();
    await expect(page).toHaveURL(/\/profile/);
  } finally {
    await cdp.send("WebAuthn.removeVirtualAuthenticator", {
      authenticatorId: device.authenticatorId,
    });
    await cdp.detach();
  }
});
