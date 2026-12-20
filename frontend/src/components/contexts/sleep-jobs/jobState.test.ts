/**
 * The experimental Sleep job controls' state rules (#3245).
 *
 * The server says why a STORED-ON switch does not take effect; a switch
 * stored off always reads `off`. Locally only the lane is known beforehand.
 * A control that cannot take effect cannot be turned on, but a switch stored
 * on while blocked stays operable so it can be turned off.
 */

import { describe, it, expect } from "vitest";
import { blockingReason, controlDisabled, stateLine } from "./jobState";

describe("blockingReason", () => {
  it.each([
    ["deployment_off"],
    ["sleep_off"],
    ["not_private"],
    ["not_writable"],
  ] as const)("is the stored state %s", (state) => {
    expect(blockingReason("sleep_lane_picker", state, true)).toBe(state);
  });

  it.each([["on"], ["off"], [undefined], [null]] as const)(
    "is null for %s with the lane on",
    (state) => {
      expect(blockingReason("sleep_lane_picker", state, true)).toBeNull();
    },
  );

  it("is lane_off for a lane job while the lane is off in the form", () => {
    expect(blockingReason("sleep_lane_questions", "off", false)).toBe(
      "lane_off",
    );
    expect(blockingReason("sleep_lane_picker", "on", false)).toBe("lane_off");
  });

  it("ignores the lane for the topic bundles", () => {
    expect(blockingReason("sleep_topic_bundles", "off", false)).toBeNull();
  });

  it("drops a stored lane_off once the lane is on in the form", () => {
    expect(blockingReason("sleep_lane_picker", "lane_off", true)).toBeNull();
  });
});

describe("controlDisabled", () => {
  it("disables a blocked control that is off", () => {
    expect(controlDisabled("sleep_off", false, false)).toBe(true);
  });

  it("keeps a blocked control that is on operable, to turn it off", () => {
    expect(controlDisabled("sleep_off", true, false)).toBe(false);
  });

  it("keeps an unblocked control operable", () => {
    expect(controlDisabled(null, false, false)).toBe(false);
  });

  it("disables everything while saving", () => {
    expect(controlDisabled(null, true, true)).toBe(true);
  });
});

describe("stateLine", () => {
  const base = { laneOn: true, storedOn: true, currentOn: true };

  it("is unknown when the server could not tell", () => {
    expect(
      stateLine({ ...base, field: "sleep_lane_picker", states: null }),
    ).toBe("unknown");
  });

  it("is unknown when the switch's state is missing", () => {
    expect(stateLine({ ...base, field: "sleep_lane_picker", states: {} })).toBe(
      "unknown",
    );
  });

  it("is the blocking reason", () => {
    expect(
      stateLine({
        ...base,
        field: "sleep_lane_picker",
        states: { sleep_lane_picker: "not_private" },
      }),
    ).toBe("not_private");
  });

  it("is on when stored on, staged on and running", () => {
    expect(
      stateLine({
        ...base,
        field: "sleep_topic_bundles",
        states: { sleep_topic_bundles: "on" },
      }),
    ).toBe("on");
  });

  it("is afterSave for an off switch staged on", () => {
    expect(
      stateLine({
        ...base,
        storedOn: false,
        field: "sleep_lane_questions",
        states: { sleep_lane_questions: "off" },
      }),
    ).toBe("afterSave");
  });

  it("is afterSave for a stored lane_off once the lane is on in the form", () => {
    expect(
      stateLine({
        ...base,
        field: "sleep_lane_picker",
        states: { sleep_lane_picker: "lane_off" },
      }),
    ).toBe("afterSave");
  });

  it("is nothing for an off switch", () => {
    expect(
      stateLine({
        ...base,
        storedOn: false,
        currentOn: false,
        field: "sleep_lane_picker",
        states: { sleep_lane_picker: "off" },
      }),
    ).toBeNull();
  });
});
