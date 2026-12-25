import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { KaguraLogo } from "./KaguraLogo";

/** SVG <image> hrefs live in the `href` attribute (SVG 2) — read it directly. */
function wordmarkImages(container: HTMLElement) {
  return Array.from(container.querySelectorAll("image")).filter((el) =>
    (el.getAttribute("href") ?? "").includes("wordmark"),
  );
}

describe("KaguraLogo image variant", () => {
  it('surface="auto" renders BOTH wordmarks, toggled by dark mode', () => {
    const { container } = render(<KaguraLogo variant="image" surface="auto" />);
    const wordmarks = wordmarkImages(container);
    expect(wordmarks).toHaveLength(2);

    const dark = wordmarks.find((el) =>
      (el.getAttribute("href") ?? "").includes("wordmark-light"),
    );
    const lightInk = wordmarks.find(
      (el) => !(el.getAttribute("href") ?? "").includes("wordmark-light"),
    );

    // Dark-ink wordmark shows in light mode, hides in dark mode.
    expect(lightInk?.getAttribute("class")).toContain("dark:hidden");
    // White wordmark hidden in light mode, shown in dark mode.
    expect(dark?.getAttribute("class")).toContain("hidden");
    expect(dark?.getAttribute("class")).toContain("dark:block");
  });

  it('surface="dark" renders only the white wordmark', () => {
    const { container } = render(<KaguraLogo variant="image" surface="dark" />);
    const wordmarks = wordmarkImages(container);
    expect(wordmarks).toHaveLength(1);
    expect(wordmarks[0].getAttribute("href")).toContain("wordmark-light");
  });

  it('surface="light" (default) renders only the dark-ink wordmark', () => {
    const { container } = render(<KaguraLogo variant="image" />);
    const wordmarks = wordmarkImages(container);
    expect(wordmarks).toHaveLength(1);
    expect(wordmarks[0].getAttribute("href")).toContain("kagura-wordmark.png");
    expect(wordmarks[0].getAttribute("href")).not.toContain("wordmark-light");
  });
  it.each(["mark", "full"] as const)(
    "draws the official five petals in the %s variant, notches cut out (#3254)",
    (variant) => {
      const { container } = render(<KaguraLogo variant={variant} />);
      const svg = container.querySelector("svg");
      const petals = Array.from(container.querySelectorAll("svg path"));
      expect(petals).toHaveLength(5);
      // The notch is part of each petal's outline: nothing masks, clips or
      // paints over the petals, so the surface behind shows through.
      expect(container.querySelectorAll("mask, clipPath, image")).toHaveLength(
        0,
      );
      expect(container.querySelectorAll("circle, line, rect")).toHaveLength(0);
      expect(container.innerHTML.toLowerCase()).not.toContain("#fffffb");

      const gradients = Array.from(
        svg?.querySelectorAll("linearGradient") ?? [],
      );
      expect(gradients).toHaveLength(5);
      for (const gradient of gradients) {
        // Left to right, as in the official mark.
        expect(gradient.getAttribute("y1")).toBe(gradient.getAttribute("y2"));
        expect(gradient.querySelectorAll("stop")).toHaveLength(5);
      }
      // Every petal is filled by its own gradient of this same svg.
      const ids = gradients.map((g) => g.id);
      expect(petals.map((p) => p.getAttribute("fill"))).toEqual(
        ids.map((id) => `url(#${id})`),
      );
    },
  );
  it("keeps the official mark's own box in the mark variant", () => {
    const { container } = render(<KaguraLogo variant="mark" />);
    const svg = container.querySelector("svg");
    expect(svg?.getAttribute("viewBox")).toBe("-4.433 -9.350 313.867 313.867");
    expect(svg?.getAttribute("aria-label")).toBe("Kagura");
  });
  it("gives each rendered mark its own gradient ids (#3254)", () => {
    const { container } = render(
      <>
        <KaguraLogo variant="mark" />
        <KaguraLogo variant="full" />
      </>,
    );
    const ids = Array.from(container.querySelectorAll("linearGradient")).map(
      (g) => g.id,
    );
    expect(ids).toHaveLength(10);
    expect(new Set(ids).size).toBe(10);
  });
});
