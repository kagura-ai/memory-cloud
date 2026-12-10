/**
 * MemoryTimelineChart period control (#3137): 7/30 days is a single-choice
 * ToggleGroup (radios in a labelled radiogroup), not two filled/outline Buttons.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";

import en from "@/messages/en.json";
import { MemoryTimelineChart } from "./MemoryTimelineChart";

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "user-1", timezone: "UTC" } }),
}));

vi.mock("recharts", () => {
  const Pass = ({ children }: { children?: React.ReactNode }) => (
    <div>{children}</div>
  );
  const Nothing = () => null;
  return {
    ResponsiveContainer: Pass,
    LineChart: Pass,
    Line: Nothing,
    XAxis: Nothing,
    YAxis: Nothing,
    Tooltip: Nothing,
    CartesianGrid: Nothing,
  };
});

function renderChart(days: 7 | 30, onDaysChange = vi.fn()) {
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <MemoryTimelineChart
        timeline={{
          workspace_id: "ws-1",
          workspace_name: "WS",
          daily_counts: [],
          memories_created_in_period: 0,
          period_start: "2026-01-01",
          period_end: "2026-01-30",
        }}
        days={days}
        onDaysChange={onDaysChange}
      />
    </NextIntlClientProvider>,
  );
  return onDaysChange;
}

describe("MemoryTimelineChart period", () => {
  it("marks the current period as the checked radio", () => {
    renderChart(30);
    screen.getByRole("radiogroup", { name: "Timeline period" });
    expect(screen.getByRole("radio", { name: "30 Days" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByRole("radio", { name: "7 Days" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
  });

  it("reports a change and ignores a click on the checked item", () => {
    const onDaysChange = renderChart(7);
    fireEvent.click(screen.getByRole("radio", { name: "7 Days" }));
    expect(onDaysChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("radio", { name: "30 Days" }));
    expect(onDaysChange).toHaveBeenCalledWith(30);
  });
});
