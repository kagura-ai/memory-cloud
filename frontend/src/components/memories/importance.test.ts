import { describe, expect, it } from "vitest";
import { importanceBadgeProps, importanceLevel } from "./importance";

describe("importanceLevel", () => {
  it("maps scores onto the 0.8 / 0.5 thresholds", () => {
    expect(importanceLevel(1)).toBe("high");
    expect(importanceLevel(0.8)).toBe("high");
    expect(importanceLevel(0.79)).toBe("medium");
    expect(importanceLevel(0.5)).toBe("medium");
    expect(importanceLevel(0.49)).toBe("low");
    expect(importanceLevel(0)).toBe("low");
  });
});

describe("importanceBadgeProps", () => {
  it("uses the primary tint for high and outlines below it, never red", () => {
    expect(importanceBadgeProps("high").variant).toBe("primary-soft");
    expect(importanceBadgeProps("medium").variant).toBe("outline");
    const low = importanceBadgeProps("low");
    expect(low.variant).toBe("outline");
    expect(low.className).toContain("text-muted-foreground");
    for (const level of ["high", "medium", "low"] as const) {
      expect(importanceBadgeProps(level).variant).not.toBe("destructive");
    }
  });
});
