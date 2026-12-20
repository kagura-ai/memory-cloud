/**
 * #3260: the operation history filters list the daily limit reset operation
 * and the workspace target type only where the deployment offers resets
 * (`offers_daily_limit_resets` in the history page, absent otherwise).
 */
import type { ReactNode } from "react";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { HistoryView } from "./HistoryView";
import type { HistoryPage } from "@/lib/api/operation-history";

const get = vi.hoisted(() => vi.fn());
vi.mock("next-intl", () => ({
  useLocale: () => "en",
  useTranslations: () => (key: string, values?: Record<string, unknown>) => values ? `${key}:${Object.values(values).join(",")}` : key,
}));
vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => ({ user: { timezone: "UTC" } }) }));
vi.mock("@/hooks/usePlanFeatures", () => ({ usePlanTierMatrix: () => null }));
vi.mock("@/hooks/useErrorGate", () => ({ useErrorGate: () => null }));
vi.mock("@/lib/api/operation-history", async importOriginal => ({
  ...await importOriginal<typeof import("@/lib/api/operation-history")>(),
  getOperationHistory: get,
}));
// Plain elements: every option is in the document without opening a menu.
vi.mock("@/components/ui/select", () => ({
  Select: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  SelectTrigger: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  SelectValue: () => null,
  SelectContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  SelectItem: ({ children, value }: { children: ReactNode; value: string }) => <div data-value={value}>{children}</div>,
}));

function page(extra: Partial<HistoryPage> = {}): HistoryPage {
  return { total: 0, total_capped: false, next_cursor: null, retention_days: 90, items: [], ...extra };
}

describe("operation history filters and daily limit resets", () => {
  beforeEach(() => get.mockReset());

  it("leave the reset operation and the workspace type out while resets are off", async () => {
    get.mockResolvedValue(page());
    render(<HistoryView workspaceId="workspace-one" />);
    expect(await screen.findByText("retention:90")).toBeInTheDocument();
    expect(screen.getByText("operations.memory.created")).toBeInTheDocument();
    expect(screen.queryByText("operations.workspace.daily_limit_reset")).toBeNull();
    expect(screen.getByText("types.sleep")).toBeInTheDocument();
    expect(screen.queryByText("types.workspace")).toBeNull();
  });

  it("list them where the deployment offers resets", async () => {
    get.mockResolvedValue(page({ offers_daily_limit_resets: true }));
    render(<HistoryView workspaceId="workspace-one" />);
    expect(await screen.findByText("operations.workspace.daily_limit_reset")).toBeInTheDocument();
    expect(screen.getByText("types.workspace")).toBeInTheDocument();
  });
});
