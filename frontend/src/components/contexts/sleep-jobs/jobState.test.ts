/**
 * The experimental Sleep job controls' state rules (#3245).
 *
 * The server says why a STORED-ON switch does not take effect; a switch
 * stored off always reads `off`. What one stored-on switch reports about the
 * context applies to its siblings too: `deployment_off` and `sleep_off` to
 * all three, `not_private` and `not_writable` to the other lane job. The
 * lane itself is known from the form. A control that cannot take effect
 * cannot be turned on, but a switch stored on while blocked stays operable,
 * both ways, until it is saved off.
 */

import { describe, it, expect } from "vitest";
import { blockingReason, controlDisabled, stateLine } from "./jobState";

const OFF = {
  sleep_lane_picker: "off",
  sleep_lane_questions: "off",
  sleep_topic_bundles: "off",
} as const;

describe("blockingReason", () => {
  it.each([
    ["deployment_off"],
    ["sleep_off"],
    ["not_private"],
    ["not_writable"],
  ] as const)("is the stored state %s", (state) => {
    expect(
      blockingReason(
        "sleep_lane_picker",
        { ...OFF, sleep_lane_picker: state },
        true,
      ),
    ).toBe(state);
  });

  it.each([["on"], ["off"]] as const)(
    "is null for %s with the lane on",
    (state) => {
      expect(
        blockingReason(
          "sleep_lane_picker",
          { ...OFF, sleep_lane_picker: state },
          true,
        ),
      ).toBeNull();
    },
  );

  it.each([[null], [undefined], [{}]] as const)(
    "is null when the server told nothing (%s)",
    (states) => {
      expect(blockingReason("sleep_lane_picker", states, true)).toBeNull();
    },
  );

  it("is lane_off for a lane job while the lane is off in the form", () => {
    expect(blockingReason("sleep_lane_questions", OFF, false)).toBe("lane_off");
    expect(
      blockingReason(
        "sleep_lane_picker",
        { ...OFF, sleep_lane_picker: "on" },
        false,
      ),
    ).toBe("lane_off");
  });

  it("ignores the lane for the topic bundles", () => {
    expect(blockingReason("sleep_topic_bundles", OFF, false)).toBeNull();
  });

  it("drops a stored lane_off once the lane is on in the form", () => {
    expect(
      blockingReason(
        "sleep_lane_picker",
        { ...OFF, sleep_lane_picker: "lane_off" },
        true,
      ),
    ).toBeNull();
  });

  it.each([["deployment_off"], ["sleep_off"]] as const)(
    "takes %s from any stored-on sibling, for every job",
    (state) => {
      const states = { ...OFF, sleep_topic_bundles: state };
      expect(blockingReason("sleep_lane_picker", states, true)).toBe(state);
      expect(blockingReason("sleep_lane_questions", states, true)).toBe(state);
      const fromLane = { ...OFF, sleep_lane_questions: state };
      expect(blockingReason("sleep_topic_bundles", fromLane, true)).toBe(state);
    },
  );

  it.each([["not_private"], ["not_writable"]] as const)(
    "takes %s from the other lane job, not for the bundles",
    (state) => {
      const states = { ...OFF, sleep_lane_picker: state };
      expect(blockingReason("sleep_lane_questions", states, true)).toBe(state);
      expect(blockingReason("sleep_topic_bundles", states, true)).toBeNull();
    },
  );

  it("still says lane_off first while the lane is off in the form", () => {
    const states = { ...OFF, sleep_lane_picker: "not_private" as const };
    expect(blockingReason("sleep_lane_questions", states, false)).toBe(
      "lane_off",
    );
  });

  it("puts sleep_off before the lane", () => {
    const states = { ...OFF, sleep_topic_bundles: "sleep_off" as const };
    expect(blockingReason("sleep_lane_picker", states, false)).toBe(
      "sleep_off",
    );
  });
});

describe("controlDisabled", () => {
  it("disables a blocked control stored off and staged off", () => {
    expect(controlDisabled("sleep_off", false, false, false)).toBe(true);
  });

  it("keeps a blocked control stored on operable, to turn it off", () => {
    expect(controlDisabled("sleep_off", true, true, false)).toBe(false);
  });

  it("keeps a blocked control stored on operable once staged off, to undo that", () => {
    expect(controlDisabled("sleep_off", true, false, false)).toBe(false);
  });

  it("keeps a blocked control staged on operable, to turn it off", () => {
    expect(controlDisabled("lane_off", false, true, false)).toBe(false);
  });

  it("keeps an unblocked control operable", () => {
    expect(controlDisabled(null, false, false, false)).toBe(false);
  });

  it("disables everything while saving", () => {
    expect(controlDisabled(null, true, true, true)).toBe(true);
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

  it("is a sibling's blocking state for an off switch", () => {
    expect(
      stateLine({
        ...base,
        storedOn: false,
        currentOn: false,
        field: "sleep_lane_questions",
        states: {
          sleep_lane_picker: "not_private",
          sleep_lane_questions: "off",
          sleep_topic_bundles: "off",
        },
      }),
    ).toBe("not_private");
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
