import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ja from "@/messages/ja.json";
import { QuotaNotice, QuotaOverview } from "./QuotaOverview";
import type { QuotaUsage } from "@/lib/api/usage";

let canUpgrade: boolean | null = true;
let planPage = true;
let referrals = false;
const push = vi.fn();
vi.mock("@/hooks/useCanUpgrade", () => ({ useCanUpgrade: () => canUpgrade }));
vi.mock("@/hooks/useSystemFeatures", () => ({ useSystemFeatures: () => ({plan_page: planPage, referrals}) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({push}) }));
const meter = (override: Partial<QuotaUsage> = {}): QuotaUsage => ({
  id: "memories", used: 80, limit: 100, bonus: 0, unit: "count", scope: "workspace", period: "current", ...override
});
function show(component: React.ReactNode) {
  return render(<NextIntlClientProvider locale="ja" messages={ja}>{component}</NextIntlClientProvider>);
}
beforeEach(() => { canUpgrade = true; planPage = true; referrals = false; push.mockClear(); });

describe("quota dashboard", () => {
  it.each([
    [500, 500, ["紹介特典 +500 を含む"], ["追加枠 +"]],
    [700, 500, ["追加枠 +200", "紹介特典 +500 を含む"], []],
    [200, 0, ["追加枠 +200"], ["紹介特典"]],
  ])("names the referral part of an extra of %s (#3310)", (bonus, referral_bonus, shown, absent) => {
    referrals = true;
    show(<QuotaOverview meters={[meter({limit: 1000 + bonus, bonus, referral_bonus})]} />);
    for (const text of shown) expect(document.body.textContent).toContain(text);
    for (const text of absent) expect(document.body.textContent).not.toContain(text);
  });
  it("keeps the referral part in the plain extra while the program is off (#3310)", () => {
    show(<QuotaOverview meters={[meter({limit: 1700, bonus: 700, referral_bonus: 500})]} />);
    expect(document.body.textContent).toContain("追加枠 +700");
    expect(document.body.textContent).not.toContain("紹介");
  });
  it("shows a stored count over the limit a revoked bonus left (#3310)", () => {
    referrals = true;
    show(<QuotaOverview meters={[meter({used: 1300, limit: 1000, bonus: 0, referral_bonus: 0})]} />);
    expect(screen.getByText("1,300 / 1,000")).toBeInTheDocument();
    expect(screen.getByText(ja.usageStats.quotaReached)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("紹介特典");
  });
  it.each([79, 80, 100])("shows an owner CTA from 80 percent (%s)", used => {
    show(<QuotaNotice meters={[meter({used})]} />);
    const button = screen.queryByRole("button", {name: ja.usageStats.reviewPlan});
    expect(Boolean(button)).toBe(used >= 80);
    if (button) {
      fireEvent.click(button);
      expect(push).toHaveBeenCalledWith("/workspace/settings/plan");
    }
  });
  it("shows owner guidance to shared members", () => {
    canUpgrade = false;
    show(<QuotaNotice meters={[meter()]} />);
    expect(screen.getByText(ja.usageStats.askOwner)).toBeInTheDocument();
    expect(screen.queryByRole("button", {name: ja.usageStats.reviewPlan})).toBeNull();
  });
  it("respects the deployment plan gate", () => {
    canUpgrade = false;
    planPage = false;
    show(<QuotaNotice meters={[meter()]} />);
    expect(screen.queryByText(ja.usageStats.askOwner)).toBeNull();
    expect(screen.queryByRole("button", {name: ja.usageStats.reviewPlan})).toBeNull();
  });
  it("reports usage against a zero allowance as reached, without a percentage", () => {
    show(<QuotaNotice meters={[meter({id: "connectors", used: 3, limit: 0}), meter({id: "analysis", used: 0, limit: 0})]} />);
    expect(screen.getByText(ja.usageStats.quotaReached)).toBeInTheDocument();
    const summary = screen.getByText(new RegExp(ja.usageStats.quotaLabels.connectors));
    expect(summary.textContent).toContain(ja.usageStats.quotaNotIncluded);
    expect(summary.textContent).not.toContain(ja.usageStats.quotaLabels.analysis);
    expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
  });
  it("leaves caps that are full by design out of the notice but keeps a real limit in it", () => {
    const freeSeats = [meter({id: "members", used: 1, limit: 1}), meter({id: "contexts", used: 1, limit: 1})];
    const { unmount } = show(<QuotaNotice meters={freeSeats} />);
    expect(screen.queryByText(ja.usageStats.quotaReached)).toBeNull();
    expect(screen.queryByRole("button", {name: ja.usageStats.reviewPlan})).toBeNull();
    unmount();
    show(<QuotaNotice meters={[...freeSeats, meter({used: 100, limit: 100})]} />);
    expect(screen.getByText(ja.usageStats.quotaReached)).toBeInTheDocument();
    const summary = screen.getByText(new RegExp(ja.usageStats.quotaLabels.memories));
    expect(summary.textContent).not.toContain(ja.usageStats.quotaLabels.members);
  });
  it("keeps the plan link on a meter that is full by design", () => {
    show(<QuotaOverview meters={[meter({id: "members", used: 1, limit: 1}), meter({id: "contexts", used: 1, limit: 3})]} />);
    expect(screen.queryByText(ja.usageStats.quotaReached)).toBeNull();
    expect(screen.getAllByRole("button", {name: ja.usageStats.reviewPlan})).toHaveLength(1);
    expect(screen.getByRole("heading", {name: ja.usageStats.quotaLabels.members})).toBeInTheDocument();
  });
  it("notes that a below-XL plan only serves existing connectors", () => {
    const { unmount } = show(<QuotaOverview meters={[meter({id: "connectors", used: 0, limit: 3, creation_included: false})]} />);
    expect(screen.getByText(ja.usageStats.quotaCreationNotIncluded)).toBeInTheDocument();
    expect(screen.getByText(/0 \/ 3/)).toBeInTheDocument();
    unmount();
    show(<QuotaOverview meters={[meter({id: "connectors", used: 0, limit: 50, creation_included: true})]} />);
    expect(screen.queryByText(ja.usageStats.quotaCreationNotIncluded)).toBeNull();
  });
  it("does not apply workspace upgrade guidance to account or spending limits", () => {
    show(<QuotaNotice meters={[meter({scope:"account"}), meter({unit:"usd"})]} />);
    expect(screen.queryByRole("alert")).toBeNull();
  });
  // #3112: the usage API reports a storage limit of 0 as 0 (no file storage),
  // never null; stored bytes against it are over, an empty store is not.
  it.each([
    [0, false],
    [1, true],
    [5 * 1024 ** 2, true],
  ])("shows a storage limit of 0 with %s bytes stored as not included", (used, reached) => {
    show(<QuotaOverview meters={[meter({id: "storage", unit: "bytes", used, limit: 0})]} />);
    expect(screen.getAllByText(new RegExp(ja.usageStats.quotaNotIncluded)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/上限なし/)).toBeNull();
    expect(Boolean(screen.queryByText(ja.usageStats.quotaReached))).toBe(reached);
    expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
  });
  it("separates account and key limits and renders zero and uncapped meters", () => {
    show(<QuotaOverview meters={[
      meter({limit:0,used:0}), meter({id:"content_chunks",limit:null}),
      meter({id:"workspaces",scope:"account"}), meter({id:"bound_key_rate",scope:"api_key",used:null,period:"minute"}),
    ]} />);
    expect(screen.getByRole("heading", {name:ja.usageStats.quotaGroups.account})).toBeInTheDocument();
    expect(screen.getByRole("heading", {name:ja.usageStats.quotaGroups.apiKey})).toBeInTheDocument();
    expect(screen.getByText(ja.usageStats.quotaNotIncluded)).toBeInTheDocument();
    expect(screen.getByText(/上限なし/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
  });
});
