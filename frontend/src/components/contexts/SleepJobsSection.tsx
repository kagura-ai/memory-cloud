"use client";

/**
 * SleepJobsSection (#3245)
 *
 * The experimental Sleep jobs of a context: the lane picker, the lane
 * questions and the topic bundles. All are off by default. The card is
 * rendered by SearchSettingsSection, which owns the stored config, the
 * staging and the one save bar: a change here is staged through `onChange`
 * and sent with the search settings, and only when it changed.
 *
 * Each control carries the Experimental badge, one helper line and a state
 * line from the server's `sleep_jobs_state` (see `sleep-jobs/jobState.ts`).
 * The switches take the context owner or a workspace owner/admin: for
 * anyone else (`locked`) they are disabled under one hint line. Revert all
 * and the answers take the editor role, which reading the search config
 * already took, so they stay.
 */

import { useCallback, useState } from "react";
import { useTranslations } from "next-intl";
import { FlaskConical } from "lucide-react";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type {
  ContextSearchConfig,
  ContextSearchConfigUpdate,
  SleepJobField,
  SleepJobState,
  SleepTopicBundles,
} from "@/lib/api/contexts";
import { ExperimentalBadge } from "./sleep-jobs/ExperimentalBadge";
import { SleepJobControl } from "./sleep-jobs/SleepJobControl";
import { LaneDecisionsPanel } from "./sleep-jobs/LaneDecisionsPanel";
import { LaneQuestionsPanel } from "./sleep-jobs/LaneQuestionsPanel";
import { TopicBundlesPanel } from "./sleep-jobs/TopicBundlesPanel";
import { useLaneLists, useLaneQuestions } from "./sleep-jobs/useSleepJobLists";
import {
  blockingReason,
  controlDisabled,
  stateLine,
} from "./sleep-jobs/jobState";

/** The job values as they stand in the form (staged, else stored). */
export interface SleepJobValues {
  sleep_lane_picker?: boolean;
  sleep_lane_questions?: boolean;
  sleep_topic_bundles?: SleepTopicBundles;
}

export type SleepJobEdits = Pick<
  ContextSearchConfigUpdate,
  "sleep_lane_picker" | "sleep_lane_questions" | "sleep_topic_bundles"
>;

interface SleepJobsSectionProps {
  contextId: string;
  /** The STORED config. */
  config: ContextSearchConfig;
  values: SleepJobValues;
  /** Whether the user facts lane is on in the form. */
  laneOn: boolean;
  dirty: Partial<Record<SleepJobField, boolean>>;
  saving: boolean;
  onChange: (patch: SleepJobEdits) => void;
  /** /system/info says the deployment does not run the jobs. */
  deploymentOff?: boolean;
  /**
   * The server says the caller may not change the job switches
   * (`lane_settings_can_change: false`): they are shown disabled.
   */
  locked?: boolean;
  /**
   * Read the stored config again: an answer was refused for a change of the
   * context (`not_private`, `not_writable`) the state should show.
   */
  onStateStale?: () => Promise<void>;
}

/**
 * The states of a questions switch stored on in which the route lists no
 * question (GET lane-questions: the deployment switch on, the lane on, the
 * context private to its creator). It lists them whatever the Sleep mode and
 * whether the creator can still write there (an answer then reads
 * `not_writable`), so questions asked before a `sleep_off` or a
 * `not_writable` stay listed and answerable here; `sleep_off` also hides the
 * lane's state, and an unknown state is read too: the route decides.
 */
const UNLISTED_QUESTION_STATES = new Set<SleepJobState | undefined>([
  "off",
  "deployment_off",
  "lane_off",
  "not_private",
]);

function isOn(value: boolean | SleepTopicBundles | undefined): boolean {
  return value === true || value === "timeline" || value === "qa";
}

type JobStates = NonNullable<ContextSearchConfig["sleep_jobs_state"]>;

/**
 * A switch stored off reads `off`, which says nothing of the deployment:
 * where /system/info says it does not run the jobs, it reads
 * `deployment_off`, so the card kept after the last switch was saved off
 * offers nothing to turn on. The server's states come first: any state but
 * `off` and `deployment_off` is computed past the deployment switch, so the
 * deployment runs the jobs whatever a stale /system/info says, and nothing
 * is rewritten.
 */
function withDeploymentOff(states: JobStates): JobStates {
  const serverSaysRunning = Object.values(states).some(
    (state) =>
      state !== undefined && state !== "off" && state !== "deployment_off",
  );
  if (serverSaysRunning) return states;
  return Object.fromEntries(
    Object.entries(states).map(([field, state]) => [
      field,
      state === "off" ? "deployment_off" : state,
    ]),
  ) as JobStates;
}

export function SleepJobsSection({
  contextId,
  config,
  values,
  laneOn,
  dirty,
  saving,
  onChange,
  deploymentOff = false,
  locked = false,
  onStateStale,
}: SleepJobsSectionProps) {
  const t = useTranslations("sleepJobs");
  const stored = config.sleep_jobs_state ?? null;
  const states = deploymentOff && stored ? withDeploymentOff(stored) : stored;

  // The lists below: read on mount and after each save (the stored config's
  // `updated_at` changes), when the server's state changes (the context
  // left private, say, which puts the picks back), and after a revert or an
  // answer.
  const reloadKey = [
    config.updated_at,
    stored?.sleep_lane_picker,
    stored?.sleep_lane_questions,
    stored?.sleep_topic_bundles,
  ].join("|");
  const laneShown =
    config.sleep_lane_picker !== undefined ||
    config.sleep_lane_questions !== undefined;
  // The questions are read, and shown, wherever the route lists them: the
  // switch stored on and none of the states the route lists none in.
  const questionsListed =
    config.sleep_lane_questions === true &&
    !UNLISTED_QUESTION_STATES.has(states?.sleep_lane_questions);
  const lane = useLaneLists(contextId, laneShown, reloadKey);
  const questions = useLaneQuestions(contextId, questionsListed, reloadKey);
  // A revert or a yes retypes memories, which changes the bundles holding
  // them (their member types, and whether they are current), so the bundle
  // list is read again too.
  const [laneChanges, setLaneChanges] = useState(0);
  const reloadAfterLaneChange = useCallback(async () => {
    setLaneChanges((n) => n + 1);
    await Promise.all([lane.reload(), questions.reload()]);
  }, [lane, questions]);

  const controlState = (field: SleepJobField) => {
    const storedOn = isOn(config[field]);
    const currentOn = isOn(values[field]);
    const reason = blockingReason(field, states, laneOn);
    return {
      currentOn,
      disabled: locked || controlDisabled(reason, storedOn, currentOn, saving),
      line: stateLine({ field, states, laneOn, storedOn, currentOn }),
    };
  };

  const renderSwitch = (
    field: "sleep_lane_picker" | "sleep_lane_questions",
    label: string,
    helper: string,
  ) => {
    const { currentOn, disabled, line } = controlState(field);
    return (
      <SleepJobControl
        id={field}
        label={label}
        helper={helper}
        line={line}
        dirty={dirty[field] === true}
        control={(describedBy) => (
          <Switch
            id={field}
            checked={currentOn}
            disabled={disabled}
            aria-describedby={describedBy}
            onCheckedChange={(checked) => onChange({ [field]: checked })}
          />
        )}
      />
    );
  };

  const bundles = controlState("sleep_topic_bundles");
  const bundlesValue = values.sleep_topic_bundles ?? "off";

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          <FlaskConical className="h-5 w-5" aria-hidden="true" />
          {t("title")}
          <ExperimentalBadge />
        </CardTitle>
        <CardDescription>{t("description")}</CardDescription>
        {locked && (
          <p className="text-sm text-muted-foreground">{t("ownerOnly")}</p>
        )}
      </CardHeader>
      <CardContent className="space-y-6">
        {config.sleep_lane_picker !== undefined &&
          renderSwitch(
            "sleep_lane_picker",
            t("picker.label"),
            t("picker.helper"),
          )}
        {config.sleep_lane_questions !== undefined &&
          renderSwitch(
            "sleep_lane_questions",
            t("questions.label"),
            t("questions.helper"),
          )}
        {config.sleep_topic_bundles !== undefined && (
          <SleepJobControl
            id="sleep_topic_bundles"
            label={t("bundles.label")}
            helper={t("bundles.helper")}
            line={bundles.line}
            dirty={dirty.sleep_topic_bundles === true}
            stacked
            control={(describedBy) => (
              <Select
                value={bundlesValue}
                disabled={bundles.disabled}
                onValueChange={(value) => {
                  // `qa` is never sent: it is not offered.
                  if (value === "off" || value === "timeline")
                    onChange({ sleep_topic_bundles: value });
                }}
              >
                <SelectTrigger
                  id="sleep_topic_bundles"
                  aria-describedby={describedBy}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="off">{t("bundles.off")}</SelectItem>
                  <SelectItem value="timeline">
                    {t("bundles.timeline")}
                  </SelectItem>
                  {/* Read-only over REST: shown only while stored. */}
                  {bundlesValue === "qa" && (
                    <SelectItem value="qa" disabled>
                      {t("bundles.qa")}
                    </SelectItem>
                  )}
                </SelectContent>
              </Select>
            )}
          />
        )}
        {laneShown && (
          <div className="space-y-6 border-t pt-6">
            <LaneDecisionsPanel
              contextId={contextId}
              config={config}
              lane={lane}
              onChanged={reloadAfterLaneChange}
            />
            {questionsListed && (
              <LaneQuestionsPanel
                contextId={contextId}
                questions={questions}
                onAnswered={reloadAfterLaneChange}
                onStateStale={onStateStale}
              />
            )}
          </div>
        )}
        {config.sleep_topic_bundles !== undefined && (
          <div className="border-t pt-6">
            <TopicBundlesPanel
              contextId={contextId}
              reloadKey={`${reloadKey}#${laneChanges}`}
            />
          </div>
        )}
      </CardContent>
    </Card>
  );
}
