/**
 * ActionButton renders the shared Button (#3137): its colours come from the
 * Button variants, not from a parallel `colors.button` table.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ActionButton } from "./ActionButton";

describe("ActionButton", () => {
  it("primary is the Button default variant", () => {
    render(<ActionButton>Invite</ActionButton>);
    const button = screen.getByRole("button", { name: "Invite" });
    expect(button).toHaveClass("bg-primary", "text-primary-foreground");
    expect(button).toHaveClass("h-9", "rounded-md", "text-sm");
  });

  it("draws an offset focus ring so it shows against the primary fill", () => {
    // --ring and --primary are the same green: a flush 1px ring on the
    // default variant would just look like a slightly larger button.
    render(<ActionButton>Save</ActionButton>);
    expect(screen.getByRole("button", { name: "Save" })).toHaveClass(
      "focus-visible:ring-2",
      "focus-visible:ring-offset-2",
      "focus-visible:ring-offset-background",
    );
  });

  it("danger maps to destructive and sm to the small size", () => {
    render(
      <ActionButton variant="danger" size="sm">
        Delete
      </ActionButton>,
    );
    expect(screen.getByRole("button", { name: "Delete" })).toHaveClass(
      "bg-destructive",
      "h-8",
    );
  });

  it("is disabled while loading and drops the icon", () => {
    render(
      <ActionButton loading icon={<span data-testid="icon" />}>
        Save
      </ActionButton>,
    );
    expect(screen.getByRole("button", { name: /Save/ })).toBeDisabled();
    expect(screen.queryByTestId("icon")).toBeNull();
  });

  it("fullWidth adds w-full", () => {
    render(<ActionButton fullWidth>Wide</ActionButton>);
    expect(screen.getByRole("button", { name: "Wide" })).toHaveClass("w-full");
  });
});
