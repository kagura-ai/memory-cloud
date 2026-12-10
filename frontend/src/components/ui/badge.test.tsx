/**
 * Badge variants (#3137).
 *
 * The primary token is brand green, so a Badge default on `bg-primary` would
 * turn every unlabelled chip into a filled green block. Default is neutral,
 * with a hover of its own: an override such as `className="bg-green-600"`
 * kept `hover:bg-primary/80`, so the chip flashed in another colour on hover.
 * The tinted semantic variants mirror Alert: every light-mode colour has a
 * dark-mode counterpart.
 */
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Badge, type BadgeProps } from "./badge";

function classesOf(variant?: BadgeProps["variant"]): string[] {
  const { container, unmount } = render(
    <Badge variant={variant}>Label</Badge>,
  );
  const classes = (container.firstChild as HTMLElement).className.split(/\s+/);
  unmount();
  return classes;
}

describe("Badge", () => {
  it("defaults to the neutral look, not the primary fill", () => {
    const classes = classesOf();
    expect(classes).toEqual(classesOf("neutral"));
    expect(classes).toContain("bg-secondary");
    expect(classes.some((c) => c.includes("primary"))).toBe(false);
  });

  it.each(["info", "success", "warning", "danger"] as const)(
    "%s sets dark-mode background and text",
    (variant) => {
      const classes = classesOf(variant);
      expect(classes.some((c) => c.startsWith("dark:bg-"))).toBe(true);
      expect(classes.some((c) => c.startsWith("dark:text-"))).toBe(true);
    },
  );

  it("primary-soft is a token tint, so it needs no dark override", () => {
    const classes = classesOf("primary-soft");
    expect(classes).toEqual(
      expect.arrayContaining(["bg-primary/10", "text-primary"]),
    );
  });
});
