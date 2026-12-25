/**
 * Kagura Logo Component — the official five-petal mark (issues #1029, #3329).
 *
 * Replaces the legacy Palatino wordmark (#51). A single self-contained,
 * theme-independent SVG: the official 5-petal mark (its five paths and
 * gradients, unchanged) plus the "Kagura AI" wordmark.
 * One SVG so it scales cleanly at every call site (sidebar h-8 → auth hero
 * h-24) without layout fiddling. The mark's petal colours are inlined hex (a
 * brand mark must not shift with the app theme), but the "Kagura" wordmark uses
 * `currentColor` so it stays legible on dark backgrounds (e.g. the dashboard
 * sidebar) — "AI" keeps the ukon accent on every theme.
 */

import { useId } from "react";

interface KaguraLogoProps {
  className?: string;
  /**
   * "full" (default) = SVG mark + SVG wordmark text (theme-adaptive via
   * currentColor — use on dark surfaces like the sidebar). "mark" = pinwheel
   * only. "image" = the official brand PNGs (mark + wordmark) embedded via
   * SVG <image> — pixel-perfect typography. Pair with `surface` to pick the
   * wordmark colour: "light" surface → dark wordmark (auth pages), "dark"
   * surface → white wordmark (e.g. the dashboard sidebar).
   */
  variant?: "full" | "mark" | "image";
  /**
   * For variant="image": tone of the surface behind the lockup. Default
   * "light". Use "auto" on theme-adaptive surfaces (e.g. the dashboard
   * sidebar, which is light in light mode and dark in dark mode): the
   * dark-ink wordmark shows in light mode and the white wordmark in dark
   * mode, so the lockup never goes invisible-on-same-tone.
   */
  surface?: "light" | "dark" | "auto";
}

const PETALS = [
  {
    // top — green
    stops: [
      ["0.05", "#33a652"],
      ["0.275", "#2e9c4f"],
      ["0.5", "#29934b"],
      ["0.725", "#248948"],
      ["0.95", "#1f8045"],
    ],
    d: "M96.752 61.558C96.752 90.288 118.511 113.933 146.448 116.92V95.301C143.727 93.405 141.943 90.258 141.943 86.692C141.943 80.896 146.64 76.199 152.435 76.199C158.229 76.199 162.927 80.896 162.927 86.692C162.927 90.258 161.143 93.405 158.422 95.301V116.92C186.359 113.933 208.117 90.288 208.117 61.558C208.117 30.805 183.187 5.875 152.435 5.875C121.682 5.875 96.752 30.805 96.752 61.558Z",
  },
  {
    // left — purple
    stops: [
      ["0.05", "#9177b4"],
      ["0.275", "#8b72b1"],
      ["0.5", "#866cae"],
      ["0.725", "#8167ac"],
      ["0.95", "#7b62a9"],
    ],
    d: "M8.649 110.611C-0.854 139.858 15.153 171.272 44.4 180.775C71.724 189.653 100.935 176.266 112.41 150.62L91.848 143.94C89.205 145.94 85.661 146.665 82.268 145.563C76.757 143.772 73.741 137.853 75.532 132.342C77.322 126.832 83.241 123.816 88.752 125.606C92.145 126.708 94.586 129.378 95.549 132.55L116.11 139.231C121.902 111.738 106.137 83.739 78.814 74.86C73.098 73.003 67.298 72.12 61.596 72.12C38.123 72.119 16.295 87.079 8.649 110.611Z",
  },
  {
    // bottom-left — pale
    stops: [
      ["0.05", "#f5eda7"],
      ["0.275", "#f0e9a6"],
      ["0.5", "#eae4a4"],
      ["0.725", "#e5dfa3"],
      ["0.95", "#e0dba2"],
    ],
    d: "M52.127 200.922C34.05 225.802 39.565 260.624 64.445 278.699C89.325 296.776 124.147 291.261 142.223 266.381C159.11 243.138 155.405 211.219 134.559 192.382L121.852 209.873C122.939 213.005 122.533 216.599 120.436 219.486C117.03 224.173 110.468 225.212 105.78 221.807C101.092 218.4 100.054 211.839 103.459 207.151C105.556 204.266 108.849 202.768 112.164 202.834L124.872 185.343C116.23 180.375 106.686 177.967 97.217 177.966C79.998 177.966 63.022 185.926 52.127 200.922Z",
  },
  {
    // bottom-right — gold
    stops: [
      ["0.05", "#f0a31f"],
      ["0.275", "#f1a118"],
      ["0.5", "#f19e10"],
      ["0.725", "#f19c09"],
      ["0.95", "#f29a02"],
    ],
    d: "M181.142 184.712L193.849 202.202C197.164 202.137 200.457 203.634 202.554 206.52C205.96 211.207 204.921 217.769 200.232 221.175C195.544 224.581 188.983 223.542 185.578 218.854C183.481 215.968 183.075 212.374 184.161 209.241L171.454 191.75C150.608 210.588 146.903 242.507 163.791 265.749C181.866 290.629 216.688 296.144 241.568 278.068C266.447 259.992 271.962 225.17 253.887 200.29C242.993 185.296 226.013 177.336 208.796 177.336C199.326 177.335 189.785 179.743 181.142 184.712Z",
  },
  {
    // right — vermilion
    stops: [
      ["0.05", "#fd6b00"],
      ["0.275", "#f66500"],
      ["0.5", "#ef5e00"],
      ["0.725", "#e95800"],
      ["0.95", "#e15100"],
    ],
    d: "M226.261 73.579C198.936 82.457 183.173 110.458 188.964 137.95L209.526 131.269C210.488 128.096 212.929 125.427 216.322 124.325C221.832 122.534 227.752 125.55 229.543 131.061C231.333 136.572 228.317 142.492 222.806 144.282C219.413 145.384 215.87 144.66 213.226 142.658L192.665 149.339C204.138 174.985 233.351 188.373 260.674 179.494C289.922 169.991 305.928 138.577 296.425 109.33C288.779 85.8 266.949 70.84 243.479 70.839C237.775 70.839 231.978 71.722 226.261 73.579Z",
  },
] as const;

// The official mark's own box (square, with its margin).
const MARK_VIEW_BOX = "-4.433 -9.350 313.867 313.867";

function Mark() {
  // One id set per rendered logo: several logos can be on one page, and a
  // fixed id resolves to the first one in the document, which paints nothing
  // when that one sits in a hidden subtree.
  const uid = `kg-${useId().replace(/:/g, "")}`;
  // Each petal is one filled path whose notch (head dot + stem towards the
  // centre) is part of the outline, so the surface behind shows through on
  // every theme (#3254). The gradients run left to right, as drawn.
  return (
    <>
      <defs>
        {PETALS.map((p, i) => (
          <linearGradient
            key={p.d}
            id={`${uid}-${i + 1}`}
            x1="0"
            y1="0"
            x2="1"
            y2="0"
          >
            {p.stops.map(([offset, color]) => (
              <stop key={offset} offset={offset} stopColor={color} />
            ))}
          </linearGradient>
        ))}
      </defs>
      {PETALS.map((p, i) => (
        <path key={p.d} fill={`url(#${uid}-${i + 1})`} d={p.d} />
      ))}
    </>
  );
}

export function KaguraLogo({
  className = "h-10 w-auto",
  variant = "full",
  surface = "light",
}: KaguraLogoProps) {
  if (variant === "mark") {
    return (
      <svg
        xmlns="http://www.w3.org/2000/svg"
        viewBox={MARK_VIEW_BOX}
        className={className}
        role="img"
        aria-label="Kagura"
      >
        <Mark />
      </svg>
    );
  }

  if (variant === "image") {
    // Official brand PNGs (transparent) embedded via SVG <image> so the lockup
    // scales with `className` and avoids the next/image <img> lint rule. On dark
    // surfaces (e.g. the sidebar) the black wordmark is swapped for a white one;
    // the mark PNG is theme-independent (transparent pinwheel) so it needs none.
    const mark = (
      <image
        href="/brand/kagura-mark.png"
        x="6"
        y="8"
        width="108"
        height="104"
      />
    );
    return (
      <svg
        xmlns="http://www.w3.org/2000/svg"
        viewBox="0 0 560 120"
        className={className}
        role="img"
        aria-label="Kagura AI"
      >
        {mark}
        {surface === "auto" ? (
          // Theme-adaptive: render both wordmarks and let dark mode toggle them
          // (display:none vs visible) so neither goes same-tone-on-same-tone.
          <>
            <image
              className="dark:hidden"
              href="/brand/kagura-wordmark.png"
              x="146"
              y="23"
              width="408"
              height="102"
            />
            <image
              className="hidden dark:block"
              href="/brand/kagura-wordmark-light.png"
              x="146"
              y="23"
              width="408"
              height="102"
            />
          </>
        ) : (
          <image
            href={
              surface === "dark"
                ? "/brand/kagura-wordmark-light.png"
                : "/brand/kagura-wordmark.png"
            }
            x="146"
            y="23"
            width="408"
            height="102"
          />
        )}
      </svg>
    );
  }

  // Full horizontal lockup: mark on the left, "Kagura AI" wordmark on the right.
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 440 120"
      className={className}
      role="img"
      aria-label="Kagura AI"
    >
      {/* The petals span x 15.5–108.5, y 12–102.5 of the lockup. */}
      <g transform="translate(13.626 10.44) scale(0.31713)">
        <Mark />
      </g>
      <text
        x="132"
        y="78"
        fontFamily="'Noto Sans JP', system-ui, -apple-system, 'Segoe UI', sans-serif"
        fontSize="56"
        fontWeight="700"
        letterSpacing="-1.5"
      >
        <tspan fill="currentColor">Kagura</tspan>
        <tspan fill="#faa916"> AI</tspan>
      </text>
    </svg>
  );
}
