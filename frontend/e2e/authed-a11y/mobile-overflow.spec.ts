import type { Page } from "@playwright/test";
import { API_URL, expect, test } from "../fixtures/admin-auth";
import { gotoAndWaitStable } from "../fixtures";

/**
 * 390px layout guard (#3138): no page of the authenticated shell scrolls
 * sideways on a phone-sized viewport, and the closed Settings tab does not
 * grow the document past the viewport (an absolutely positioned descendant
 * escaping `main`, which drew a second scrollbar).
 *
 * NON-HERMETIC: needs a live backend and the seeded admin, like the rest of
 * `e2e/authed-a11y/` (auth comes from the `authed` project's storageState).
 * Run locally via `npm run test:a11y:authed` with E2E_ADMIN_* set.
 *
 * `scrollWidth` counts overflowing content even under `overflow-x: hidden`,
 * so `main`'s safety net does not hide a real overflow from this check.
 */

const VIEWPORT = { width: 390, height: 844 };
const LANDMARK = "main h1";
const E2E_CONTEXT_NAME = "e2e-layout-390";

test.use({ viewport: VIEWPORT, locale: "en-US" });

/**
 * A context the admin can open: the first listed one, else a new one.
 * Returns null when none can be created because the vector store is not
 * reachable: CI's authed lane runs Postgres and Redis only, so creating a
 * context answers 502 there. Any other failure still fails the test.
 */
async function contextId(page: Page): Promise<string | null> {
  const list = await page.request.get(`${API_URL}/api/v1/contexts`);
  expect(list.ok(), `listing contexts failed (${list.status()})`).toBe(true);
  const { contexts } = (await list.json()) as { contexts: { id: string }[] };
  if (contexts.length > 0) return contexts[0].id;
  const created = await page.request.post(`${API_URL}/api/v1/contexts`, {
    data: { name: E2E_CONTEXT_NAME },
  });
  if (created.status() === 502) return null;
  expect(
    created.ok(),
    `creating a context failed (${created.status()}): ${await created.text()}`,
  ).toBe(true);
  return ((await created.json()) as { id: string }).id;
}

async function horizontalOverflow(page: Page) {
  return page.evaluate(() => {
    const root = document.scrollingElement ?? document.documentElement;
    const main = document.querySelector("main");
    return {
      document: { scrollWidth: root.scrollWidth, clientWidth: root.clientWidth },
      main: main
        ? { scrollWidth: main.scrollWidth, clientWidth: main.clientWidth }
        : null,
    };
  });
}

async function expectNoHorizontalOverflow(page: Page, path: string) {
  await gotoAndWaitStable(page, path, LANDMARK);
  // The mobile top bar reserves its own row for the menu button.
  await expect(page.getByTestId("mobile-top-bar")).toBeVisible();
  const sizes = await horizontalOverflow(page);
  expect(sizes.main, "the authenticated shell has a <main>").not.toBeNull();
  expect(
    sizes.document.scrollWidth,
    `${path}: the document scrolls sideways at 390px`,
  ).toBeLessThanOrEqual(sizes.document.clientWidth);
  expect(
    sizes.main!.scrollWidth,
    `${path}: <main> scrolls sideways at 390px`,
  ).toBeLessThanOrEqual(sizes.main!.clientWidth);
}

test.describe("390px: no horizontal overflow (#3138)", () => {
  for (const path of [
    "/workspace/dashboard",
    "/workspace/contexts",
    "/workspace/members",
    "/workspace/cost",
    "/admin/users",
  ]) {
    test(path, async ({ page }) => {
      await expectNoHorizontalOverflow(page, path);
    });
  }

  test("/workspace/contexts/[id]?tab=settings", async ({ page }) => {
    const id = await contextId(page);
    test.skip(
      id === null,
      "no context, and none can be created without a vector store (CI's authed lane)",
    );
    await expectNoHorizontalOverflow(page, `/workspace/contexts/${id}?tab=settings`);
    // The Settings panel holds two closed (sr-only, absolutely positioned)
    // unsaved-changes bars. With `main` as their containing block they no
    // longer extend the document, so the page itself never scrolls.
    await expect(page.getByRole("tabpanel")).toBeVisible();
    const documentScroll = await page.evaluate(() => {
      const root = document.scrollingElement ?? document.documentElement;
      return { scrollHeight: root.scrollHeight, clientHeight: root.clientHeight };
    });
    expect(
      documentScroll.scrollHeight,
      "the document grows past the viewport on the Settings tab",
    ).toBeLessThanOrEqual(documentScroll.clientHeight);
  });
});
