/**
 * EligibleOnGrantControl (#3114): the workspace's `eligible_on_grant`
 * permission in the Change Tier dialog. It reads the admin plan row, saves a
 * change at once, goes back to the stored value when the save fails and shows
 * failures inside the dialog.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { EligibleOnGrantControl } from "./EligibleOnGrantControl";

const mockGet = vi.fn();
const mockUpdate = vi.fn();
vi.mock("@/lib/api/admin", async () => {
  const actual =
    await vi.importActual<typeof import("@/lib/api/admin")>("@/lib/api/admin");
  return {
    ...actual,
    getAdminWorkspacePlan: (...args: unknown[]) => mockGet(...args),
    updateWorkspaceEligibleOnGrant: (...args: unknown[]) => mockUpdate(...args),
  };
});

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("next-intl", () => ({
  useTranslations:
    (namespace: string) => (key: string, params?: Record<string, unknown>) =>
      `${namespace}.${key}${params ? ` ${JSON.stringify(params)}` : ""}`,
  useLocale: () => "en",
}));

// The strings name the top tier by the label the dialog shows for it.
const PLAN_LABEL = "Top";
const LABEL = `admin.plans.eligibleOnGrant.label {"plan":"${PLAN_LABEL}"}`;

function row(over: Record<string, unknown> = {}) {
  return {
    id: "ws-1",
    name: "Granted",
    plan_name: "promax",
    entitlement_source: "admin_grant",
    eligible_on_grant: false,
    ...over,
  };
}

function renderControl() {
  render(
    <EligibleOnGrantControl
      workspaceId="ws-1"
      workspaceName="Granted"
      planLabel={PLAN_LABEL}
    />,
  );
}

async function loadedSwitch() {
  const toggle = await screen.findByRole("switch", { name: LABEL });
  await waitFor(() => expect(toggle).not.toBeDisabled());
  return toggle;
}

beforeEach(() => {
  mockGet.mockReset();
  mockUpdate.mockReset();
  mockToast.mockReset();
});

describe("EligibleOnGrantControl", () => {
  it("is disabled with a loading line until the row is read", async () => {
    let resolve: (value: unknown) => void = () => {};
    mockGet.mockReturnValue(new Promise((r) => (resolve = r)));
    renderControl();
    expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled();
    expect(
      screen.getByText("admin.plans.eligibleOnGrant.loading"),
    ).toBeInTheDocument();
    resolve(row({ eligible_on_grant: true }));
    const toggle = await loadedSwitch();
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(mockGet).toHaveBeenCalledWith("ws-1");
    expect(screen.getByText(LABEL, { selector: "label" })).toBeInTheDocument();
    expect(
      screen.getByText(
        `admin.plans.eligibleOnGrant.description {"plan":"${PLAN_LABEL}"}`,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("admin.plans.eligibleOnGrant.loading"),
    ).toBeNull();
  });

  it("sets the permission and toasts success", async () => {
    mockGet.mockResolvedValue(row());
    mockUpdate.mockResolvedValue({
      message: "Permission set",
      eligible_on_grant: true,
      changed: true,
    });
    renderControl();
    fireEvent.click(await loadedSwitch());
    await waitFor(() => expect(mockUpdate).toHaveBeenCalledWith("ws-1", true));
    await waitFor(() =>
      expect(screen.getByRole("switch", { name: LABEL })).toHaveAttribute(
        "aria-checked",
        "true",
      ),
    );
    expect(mockToast).toHaveBeenCalledWith(
      expect.objectContaining({
        description:
          'admin.plans.eligibleOnGrant.setSuccess {"name":"Granted"}',
      }),
    );
  });

  it("clears the permission", async () => {
    mockGet.mockResolvedValue(row({ eligible_on_grant: true }));
    mockUpdate.mockResolvedValue({
      message: "Permission cleared",
      eligible_on_grant: false,
      changed: true,
    });
    renderControl();
    fireEvent.click(await loadedSwitch());
    await waitFor(() => expect(mockUpdate).toHaveBeenCalledWith("ws-1", false));
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({
          description:
            'admin.plans.eligibleOnGrant.clearSuccess {"name":"Granted"}',
        }),
      ),
    );
  });

  it("goes back to the stored value and shows the error in the dialog when the save fails", async () => {
    mockGet.mockResolvedValue(row());
    mockUpdate.mockRejectedValue(new Error("Workspace not found"));
    renderControl();
    fireEvent.click(await loadedSwitch());
    expect(await screen.findByText("Workspace not found")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: LABEL })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("says the value is not used while the plan comes from billing", async () => {
    mockGet.mockResolvedValue(
      row({ entitlement_source: "external_billing", eligible_on_grant: true }),
    );
    renderControl();
    await loadedSwitch();
    expect(
      screen.getByText("admin.plans.eligibleOnGrant.billingNote"),
    ).toBeInTheDocument();
  });

  it("shows a load failure inside the dialog and keeps the switch disabled", async () => {
    mockGet.mockRejectedValue(new Error("boom"));
    renderControl();
    expect(
      await screen.findByText("admin.plans.eligibleOnGrant.loadError"),
    ).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled();
    expect(
      screen.queryByText("admin.plans.eligibleOnGrant.loading"),
    ).toBeNull();
  });
});
