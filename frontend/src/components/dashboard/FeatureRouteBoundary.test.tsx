import { useEffect } from "react";
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FeatureRouteBoundary } from "./FeatureRouteBoundary";
import en from "@/messages/en.json";

const fixture = vi.hoisted(() => ({
  path: "/workspace/resources",
  role: "member",
  systemRole: "user",
  loading: false,
  flags: { plan_page: true, byok: true, cost_display: true, system_admin: true } as Record<string, boolean>,
  infoPending: false,
  planExcluded: true,
  lookupFailed: false,
  request: vi.fn(),
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  usePathname: () => fixture.path,
  useRouter: () => ({ push: vi.fn(), replace: fixture.replace }),
}));
vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: fixture.systemRole } }) }));
vi.mock("@/contexts/WorkspaceContext", () => ({ useWorkspace: () => ({
  currentWorkspace: { id: "selected", name: "Selected workspace", plan_name: "sm", current_user_role: fixture.role },
  currentWorkspaceId: "selected", loading: fixture.loading,
}) }));
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => (fixture.infoPending ? null : { features: fixture.flags }),
  useSystemFeatures: () => fixture.flags,
  isSystemInfoUnavailable: () => fixture.lookupFailed,
}));
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () => [
    { name: "sm", resources: !fixture.planExcluded, sleep_enabled_contexts_limit: 0 },
    { name: "xl", resources: true, sleep_enabled_contexts_limit: 2, display_name: "XL" },
  ],
}));
function ProtectedPage() {
  useEffect(() => { fixture.request(); }, []);
  return <p>protected contents</p>;
}
function view(landing = false) {
  return <NextIntlClientProvider locale="en" messages={en}><FeatureRouteBoundary landing={landing}><ProtectedPage /></FeatureRouteBoundary></NextIntlClientProvider>;
}
beforeEach(() => {
  fixture.path = "/workspace/resources"; fixture.role = "member"; fixture.systemRole = "user";
  fixture.loading = false; fixture.planExcluded = true; fixture.lookupFailed = false; fixture.flags.plan_page = true; fixture.flags.byok = true;
  fixture.flags.system_admin = true; fixture.infoPending = false;
  fixture.request.mockClear();
  fixture.replace.mockClear();
});
describe("viewer dashboard landing", () => {
  it("sends a viewer who lands on the dashboard to contexts without loading statistics", () => {
    fixture.path = "/workspace/dashboard"; fixture.role = "viewer";
    render(view(true));
    expect(fixture.replace).toHaveBeenCalledWith("/workspace/contexts");
    expect(screen.queryByText(en.featureAccess.member)).toBeNull();
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("explains the role when a viewer opens the dashboard from the menu", () => {
    fixture.path = "/workspace/dashboard"; fixture.role = "viewer";
    render(view(false));
    expect(screen.getByRole("heading", { level: 1, name: en.sidebar.dashboard })).toBeInTheDocument();
    expect(screen.getByText(en.featureAccess.member)).toBeInTheDocument();
    expect(fixture.replace).not.toHaveBeenCalled();
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("keeps the dashboard for a member who lands on it", () => {
    fixture.path = "/workspace/dashboard"; fixture.role = "member";
    render(view(true));
    expect(screen.getByText("protected contents")).toBeInTheDocument();
    expect(fixture.replace).not.toHaveBeenCalled();
  });
  it("does not redirect while the workspace role is still loading", () => {
    fixture.path = "/workspace/dashboard"; fixture.role = "viewer"; fixture.loading = true;
    render(view(true));
    expect(fixture.replace).not.toHaveBeenCalled();
  });
});
describe("feature routes", () => {
  it("explains both resource restrictions without loading a protected list or enabling billing", () => {
    render(view());
    expect(screen.getByRole("heading", { level: 1, name: en.sidebar.resources })).toBeInTheDocument();
    expect(screen.getByText(/Only the workspace owner/i)).toBeInTheDocument();
    expect(screen.getByText("New resources require the XL plan")).toBeInTheDocument();
    expect(fixture.request).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /upgrade/i })).toBeNull();
  });
  it("shows the independent sleep plan limit to a viewer without loading reports", () => {
    fixture.path = "/workspace/sleep-reports"; fixture.role = "viewer"; render(view());
    expect(screen.getByText(en.featureAccess.admin)).toBeInTheDocument();
    expect(screen.getAllByText(/XL/i).length).toBeGreaterThan(0);
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it.each(["/admin", "/admin/users/any-id", "/admin/sleep-reports/not-an-id"])(
    "a workspace owner who is not a system admin gets not-found at %s (#2767)", (path) => {
      fixture.path = path; fixture.role = "owner";
      render(view());
      expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("404");
      expect(screen.getByText("The page you are looking for does not exist.")).toBeInTheDocument();
      expect(screen.queryByText(/system administrator/i)).toBeNull();
      expect(fixture.request).not.toHaveBeenCalled();
    },
  );
  it("a system admin gets not-found where the deployment does not serve the admin surface (#2767)", () => {
    fixture.path = "/admin/users"; fixture.systemRole = "admin"; fixture.flags.system_admin = false;
    render(view());
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("404");
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("a system admin gets not-found when the flag is absent (fail closed, #2767)", () => {
    fixture.path = "/admin/users"; fixture.systemRole = "admin"; delete fixture.flags.system_admin;
    render(view());
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("404");
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("a system admin reaches the admin page where the deployment serves it", () => {
    fixture.path = "/admin/users"; fixture.systemRole = "admin";
    render(view());
    expect(screen.getByText("protected contents")).toBeInTheDocument();
    expect(fixture.request).toHaveBeenCalled();
  });
  it("waits for /system/info before deciding an admin route", () => {
    fixture.path = "/admin/users"; fixture.systemRole = "admin"; fixture.infoPending = true;
    render(view());
    expect(screen.getByText(en.common.loading)).toBeInTheDocument();
    expect(screen.queryByText("404")).toBeNull();
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("offers a retry, not a verdict, when /system/info failed on an admin route", () => {
    fixture.path = "/admin/users"; fixture.systemRole = "admin"; fixture.lookupFailed = true;
    render(view());
    expect(screen.getByRole("button", { name: en.featureAccess.retry })).toBeInTheDocument();
    expect(screen.queryByText("404")).toBeNull();
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("preserves the page for authorized lower-tier users with existing objects", () => {
    fixture.role = "owner"; render(view());
    expect(screen.getByText("protected contents")).toBeInTheDocument();
  });
  it("sends deployment-disabled Plan to General and distinguishes a failed feature lookup (#3139)", () => {
    fixture.path = "/workspace/settings/plan"; fixture.role = "owner"; fixture.flags.plan_page = false;
    const { rerender } = render(view());
    expect(fixture.replace).toHaveBeenCalledWith("/workspace/settings/general");
    expect(screen.getByText(en.common.loading)).toBeInTheDocument();
    expect(screen.queryByText(en.featureAccess.deployment)).toBeNull();
    expect(fixture.request).not.toHaveBeenCalled();
    fixture.replace.mockClear();
    fixture.lookupFailed = true; rerender(view());
    expect(fixture.replace).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: en.featureAccess.retry })).toBeInTheDocument();
    expect(screen.queryByText(en.featureAccess.deployment)).toBeNull();
    expect(fixture.request).not.toHaveBeenCalled();
  });
  it("keeps the owner's external-key console mounted when BYOK is disabled", () => {
    // #1613/#1616: stored keys are still used with BYOK off, so the owner
    // keeps the list / disable / delete console; the page hides provisioning.
    fixture.path = "/workspace/integrations/external-keys";
    fixture.role = "owner";
    fixture.flags.byok = false;
    render(view());
    expect(screen.getByText("protected contents")).toBeInTheDocument();
    expect(screen.queryByText(en.featureAccess.currentlyUnavailable)).toBeNull();
    expect(fixture.request).toHaveBeenCalled();
  });
  it("shows an unavailable notice without mounting external keys for a non-owner when BYOK is disabled", () => {
    fixture.path = "/workspace/integrations/external-keys";
    fixture.role = "admin";
    fixture.flags.byok = false;
    render(view());
    expect(screen.getByText(en.featureAccess.currentlyUnavailable)).toBeInTheDocument();
    expect(fixture.request).not.toHaveBeenCalled();
  });

  it("withholds the plan child when switching from an owned to a joined workspace", () => {
    fixture.path = "/workspace/settings/plan"; fixture.role = "owner";
    const { rerender } = render(view()); fixture.request.mockClear();
    fixture.loading = true; rerender(view());
    expect(screen.queryByText("protected contents")).toBeNull();
    fixture.loading = false; fixture.role = "viewer"; rerender(view());
    expect(screen.queryByText("protected contents")).toBeNull();
    expect(fixture.request).not.toHaveBeenCalled();
  });
});
