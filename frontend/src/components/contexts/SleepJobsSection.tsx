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
}

function isOn(value: boolean | SleepTopicBundles | undefined): boolean {
  return value === true || value === "timeline" || value === "qa";
}

export function SleepJobsSection({
  contextId,
  config,
  values,
  laneOn,
  dirty,
  saving,
  onChange,
}: SleepJobsSectionProps) {
  const t = useTranslations("sleepJobs");
  const states = config.sleep_jobs_state ?? null;

  // The lists below: read on mount and after each save (the stored config's
  // `updated_at` changes), and after a revert or an answer.
  const reloadKey = config.updated_at;
  const laneShown =
    config.sleep_lane_picker !== undefined ||
    config.sleep_lane_questions !== undefined;
  // Questions exist only while the stored job runs (the route answers an
  // empty list otherwise), so they are read only then.
  const questionsOn = states?.sleep_lane_questions === "on";
  const lane = useLaneLists(contextId, laneShown, reloadKey);
  const questions = useLaneQuestions(contextId, questionsOn, reloadKey);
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
      disabled: controlDisabled(reason, storedOn, currentOn, saving),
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
                  className="w-36"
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
              openQuestions={questionsOn ? (questions.data?.length ?? 0) : 0}
              onChanged={reloadAfterLaneChange}
            />
            {questionsOn && (
              <LaneQuestionsPanel
                contextId={contextId}
                questions={questions}
                onAnswered={reloadAfterLaneChange}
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
