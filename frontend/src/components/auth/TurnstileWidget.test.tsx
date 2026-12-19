/**
 * TurnstileWidget (#3243): the script is added once and only when the widget
 * is mounted, the widget is rendered explicitly with the site key and the
 * form's action, its id is kept for reset and removal, and the form hears
 * the token and every moment it stops being usable.
 */
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string) => k,
}));

import {
  __resetTurnstileScript,
  TURNSTILE_SCRIPT_SRC,
  TurnstileWidget,
  type TurnstileHandle,
} from "./TurnstileWidget";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";

type RenderOptions = Parameters<
  NonNullable<typeof window.turnstile>["render"]
>[1];

const api = {
  render: vi.fn<(el: HTMLElement, options: RenderOptions) => string>(),
  reset: vi.fn<(id: string) => void>(),
  remove: vi.fn<(id: string) => void>(),
};
let added: HTMLScriptElement[] = [];

/** The script "arrives": the global exists, then `onload` fires. */
async function scriptLoads() {
  await act(async () => {
    window.turnstile = api;
    added[0].onload?.(new Event("load"));
  });
}

function lastOptions(): RenderOptions {
  return api.render.mock.calls[api.render.mock.calls.length - 1][1];
}

beforeEach(() => {
  added = [];
  __resetTurnstileScript();
  delete window.turnstile;
  api.render.mockReset();
  api.reset.mockReset();
  api.remove.mockReset();
  let n = 0;
  api.render.mockImplementation(() => `widget-${++n}`);
  // Nothing is fetched: the element is captured instead of inserted.
  vi.spyOn(document.head, "appendChild").mockImplementation((node) => {
    added.push(node as HTMLScriptElement);
    return node;
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  delete window.turnstile;
});

describe("TurnstileWidget", () => {
  it("adds the explicit-render script and renders with the key and action", async () => {
    const onToken = vi.fn();
    render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );

    expect(added).toHaveLength(1);
    expect(added[0].src).toBe(TURNSTILE_SCRIPT_SRC);
    expect(TURNSTILE_SCRIPT_SRC).toBe(
      "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit",
    );
    expect(api.render).not.toHaveBeenCalled();

    await scriptLoads();

    expect(api.render).toHaveBeenCalledTimes(1);
    expect(api.render.mock.calls[0][0]).toBe(
      screen.getByTestId("turnstile-widget"),
    );
    expect(lastOptions()).toMatchObject({
      sitekey: SITE_KEY,
      action: "login",
      theme: "auto",
    });
    expect(onToken).not.toHaveBeenCalled();
  });

  it("passes the theme the form asks for", async () => {
    render(
      <TurnstileWidget
        siteKey={SITE_KEY}
        action="email_signup"
        onToken={vi.fn()}
        theme="light"
      />,
    );
    await scriptLoads();
    expect(lastOptions()).toMatchObject({
      action: "email_signup",
      theme: "light",
    });
  });

  it("hands the token to the form, and null when it stops being usable", async () => {
    const onToken = vi.fn();
    render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );
    await scriptLoads();
    const options = lastOptions();

    act(() => options.callback("tok-1"));
    expect(onToken).toHaveBeenLastCalledWith("tok-1");

    act(() => options["expired-callback"]());
    expect(onToken).toHaveBeenLastCalledWith(null);

    act(() => options.callback("tok-2"));
    act(() => options["error-callback"]());
    expect(onToken).toHaveBeenLastCalledWith(null);

    act(() => options.callback("tok-3"));
    act(() => options["timeout-callback"]());
    expect(onToken).toHaveBeenLastCalledWith(null);
  });

  it("reset drops the token and resets this widget by its id", async () => {
    const onToken = vi.fn();
    const ref = createRef<TurnstileHandle>();
    render(
      <TurnstileWidget
        ref={ref}
        siteKey={SITE_KEY}
        action="login"
        onToken={onToken}
      />,
    );
    await scriptLoads();
    act(() => lastOptions().callback("tok-1"));

    act(() => ref.current?.reset());

    expect(onToken).toHaveBeenLastCalledWith(null);
    expect(api.reset).toHaveBeenCalledTimes(1);
    expect(api.reset).toHaveBeenCalledWith("widget-1");
  });

  it("reset before the script arrived only drops the token", () => {
    const onToken = vi.fn();
    const ref = createRef<TurnstileHandle>();
    render(
      <TurnstileWidget
        ref={ref}
        siteKey={SITE_KEY}
        action="login"
        onToken={onToken}
      />,
    );

    act(() => ref.current?.reset());

    expect(onToken).toHaveBeenLastCalledWith(null);
    expect(api.reset).not.toHaveBeenCalled();
  });

  it("removes its widget and drops the token on unmount", async () => {
    const onToken = vi.fn();
    const { unmount } = render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );
    await scriptLoads();
    act(() => lastOptions().callback("tok-1"));

    unmount();

    expect(api.remove).toHaveBeenCalledTimes(1);
    expect(api.remove).toHaveBeenCalledWith("widget-1");
    expect(onToken).toHaveBeenLastCalledWith(null);
  });

  it("renders nothing when it was unmounted before the script arrived", async () => {
    const { unmount } = render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={vi.fn()} />,
    );
    unmount();

    await scriptLoads();

    expect(api.render).not.toHaveBeenCalled();
    expect(api.remove).not.toHaveBeenCalled();
  });

  it("adds the script once for several widgets, each with its own id", async () => {
    const first = createRef<TurnstileHandle>();
    const second = createRef<TurnstileHandle>();
    render(
      <>
        <TurnstileWidget
          ref={first}
          siteKey={SITE_KEY}
          action="login"
          onToken={vi.fn()}
        />
        <TurnstileWidget
          ref={second}
          siteKey={SITE_KEY}
          action="email_signup"
          onToken={vi.fn()}
        />
      </>,
    );
    expect(added).toHaveLength(1);

    await scriptLoads();
    expect(api.render).toHaveBeenCalledTimes(2);

    act(() => second.current?.reset());
    expect(api.reset).toHaveBeenCalledWith("widget-2");
    expect(api.reset).not.toHaveBeenCalledWith("widget-1");
  });

  it("does not add the script again when it is already there", async () => {
    window.turnstile = api;
    render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={vi.fn()} />,
    );
    await act(async () => {});

    expect(added).toHaveLength(0);
    expect(api.render).toHaveBeenCalledTimes(1);
  });

  it("says so when the script cannot be loaded, and tries again on the next mount", async () => {
    const onToken = vi.fn();
    const { unmount } = render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );
    await act(async () => {
      added[0].onerror?.(new Event("error"));
    });

    expect(screen.getByRole("alert").textContent).toBe("loadFailed");
    expect(api.render).not.toHaveBeenCalled();
    expect(onToken).not.toHaveBeenCalledWith(expect.any(String));

    unmount();
    render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );
    expect(added).toHaveLength(2);
  });

  it("says so when the script loads without the API (a blocker's stub), and tries again", async () => {
    const onToken = vi.fn();
    const { unmount } = render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );
    // `onload` fires, but nothing defined `window.turnstile`.
    await act(async () => {
      added[0].onload?.(new Event("load"));
    });

    expect(screen.getByRole("alert").textContent).toBe("loadFailed");
    expect(api.render).not.toHaveBeenCalled();
    expect(onToken).not.toHaveBeenCalledWith(expect.any(String));

    unmount();
    render(
      <TurnstileWidget siteKey={SITE_KEY} action="login" onToken={onToken} />,
    );
    expect(added).toHaveLength(2);
    await act(async () => {
      window.turnstile = api;
      added[1].onload?.(new Event("load"));
    });
    expect(api.render).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
