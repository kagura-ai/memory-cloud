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
    "cuts the notches out of the %s mark instead of painting them (#3254)",
    (variant) => {
      const { container } = render(<KaguraLogo variant={variant} />);
      const mask = container.querySelector("mask");
      expect(mask?.id).toMatch(/^kg-notches-/);
      // An explicit region: the default one follows the viewport and would cut
      // the lower petals of the wide lockup.
      expect(mask?.getAttribute("width")).toBe("200");
      expect(mask?.getAttribute("height")).toBe("200");
      // The petals are the masked group; the notch shapes live in the mask only.
      const petals = container.querySelector(`g[mask="url(#${mask?.id})"]`);
      expect(petals?.querySelectorAll("circle")).toHaveLength(5);
      expect(mask?.querySelectorAll("line")).toHaveLength(5);
      const painted = Array.from(
        container.querySelectorAll("svg line, svg > g > g > line"),
      ).filter((el) => !mask?.contains(el));
      expect(painted).toHaveLength(0);
      expect(container.innerHTML.toLowerCase()).not.toContain("#fffffb");
    },
  );
  it("gives each rendered mark its own mask id (#3254)", () => {
    const { container } = render(
      <>
        <KaguraLogo variant="mark" />
        <KaguraLogo variant="full" />
      </>,
    );
    const ids = Array.from(container.querySelectorAll("mask")).map((m) => m.id);
    expect(new Set(ids).size).toBe(2);
  });
});
