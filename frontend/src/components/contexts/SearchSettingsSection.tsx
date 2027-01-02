/**
 * SearchSettingsSection
 *
 * Self-contained section for search/reranker settings within the Settings tab.
 * Contains hybrid search weights, reranker config, content chunk vectors
 * (#2104), embedding info, and an in-flow sticky save bar for the numeric
 * fields. The content chunk switch saves on its own (#2159).
 * Extracted from contexts/[id]/search-settings/page.tsx (#232).
 */

"use client";

import { useEffect, useRef, useState, useCallback } from "react";
import { useFormatter, useTranslations } from "next-intl";
import Link from "next/link";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  Settings,
  AlertCircle,
  Info,
  Database,
  Sparkles,
  Layers,
} from "lucide-react";
import {
  getContextSearchConfig,
  updateContextSearchConfig,
  type ContentChunksDisabledReason,
  type ContextFusion,
  type ContextSearchConfig,
  type ContextSearchConfigUpdate,
} from "@/lib/api/contexts";
import {
  listExternalAPIKeys,
  type ExternalAPIKey,
} from "@/lib/api/external-keys";
import { apiClient } from "@/lib/api/base";
import type { SleepMode } from "@/lib/types/context";
import { useToast } from "@/hooks/use-toast";
import {
  isSystemInfoUnavailable,
  useSystemFeatures,
  useSystemInfo,
} from "@/hooks/useSystemFeatures";
import { useFeatureGate } from "@/hooks/useFeatureGate";
import { FeatureGateNotice } from "@/components/common/FeatureGateNotice";
import { UnsavedChangesBar } from "@/components/contexts/UnsavedChangesBar";
import { SearchPurposeSelect } from "@/components/contexts/SearchPurposeSelect";
import {
  SleepJobsSection,
  type SleepJobEdits,
} from "@/components/contexts/SleepJobsSection";
import {
  PRESET_SEARCH_PURPOSES,
  SEARCH_PURPOSE_PRESETS,
  matchSearchPurpose,
  type PresetSearchPurpose,
} from "@/lib/searchPurposes";
import {
  RERANKER_DEFAULT_MODELS,
  RERANKER_PROVIDER_LABELS,
  RERANKER_PROVIDER_MODELS,
  isRerankerKeyProvider,
} from "@/lib/rerankerKeys";
import { ExternalRerankerNotice } from "@/components/contexts/ExternalRerankerNotice";
import { cn } from "@/styles/design-tokens";

interface TelemetryServiceStatus {
  status: string;
  details?: Record<string, unknown>;
}

interface TelemetryResponse {
  services: Record<string, TelemetryServiceStatus>;
}

// #3393: the model ids as they are; the line under the select compares them.
const modelOptions = (models: readonly string[]) =>
  models.map((model) => ({ value: model, label: model }));
const VOYAGE_MODELS = modelOptions(RERANKER_PROVIDER_MODELS.voyage);
const COHERE_MODELS = modelOptions(RERANKER_PROVIDER_MODELS.cohere);

const SELF_HOSTED_MODELS = [
  {
    value: "dengcao/Qwen3-Reranker-8B:Q5_K_M",
    label: "Qwen3-Reranker-8B (Best quality)",
  },
  {
    value: "bge-reranker-v2-m3",
    label: "BGE Reranker v2 M3 (Multilingual)",
  },
];

/**
 * The fields the save bar stages (#2159). The content chunk switch is not
 * among them: it saves as soon as it is confirmed. The
 * first six are also the fields the PUT body requires; `fusion` (#2980),
 * `user_facts_lane` (#3014), `user_fact_mark` (#3095), the lane's two caps
 * and the experimental Sleep job switches (#3245) are optional on the server
 * and sent only when they changed.
 */
const STAGED_FIELDS = [
  "semantic_weight",
  "bm25_weight",
  "fetch_factor",
  "use_rerank",
  "reranker_provider",
  "reranker_model",
  "fusion",
  "user_facts_lane",
  "user_fact_mark",
  "user_facts_lane_rows",
  "user_facts_lane_chars",
  "sleep_lane_picker",
  "sleep_lane_questions",
  "sleep_topic_bundles",
] as const;
type StagedField = (typeof STAGED_FIELDS)[number];
type StagedEdits = Partial<Pick<ContextSearchConfigUpdate, StagedField>>;
type ToggleField = "content_chunks_enabled";

/**
 * #3245: the lane settings only the context owner or a workspace owner/admin
 * may change (403 `lane_settings_owner_only` for anyone else). Where the
 * server says the caller may not (`lane_settings_can_change: false`), they
 * are shown disabled, never staged and never sent.
 */
const LANE_SETTING_FIELDS = [
  "user_facts_lane_rows",
  "user_facts_lane_chars",
  "sleep_lane_picker",
  "sleep_lane_questions",
  "sleep_topic_bundles",
] as const satisfies readonly StagedField[];

/** #3245: the staged edits without the lane settings. */
function withoutLaneSettings(edits: StagedEdits): StagedEdits {
  const rest = { ...edits };
  for (const field of LANE_SETTING_FIELDS) delete rest[field];
  return rest;
}

/** #3245: the ranges the server accepts for the lane's two caps. */
const LANE_CAPS = {
  user_facts_lane_rows: { min: 1, max: 20 },
  user_facts_lane_chars: { min: 500, max: 20000 },
} as const;
type LaneCapField = keyof typeof LANE_CAPS;

/** #3245: a staged cap the server would refuse (null clears it, so it is
 * valid; NaN is text the input could not parse). */
function capOutOfRange(field: LaneCapField, value: number | null | undefined) {
  if (value === undefined || value === null) return false;
  const { min, max } = LANE_CAPS[field];
  return !Number.isInteger(value) || value < min || value > max;
}

const DEFAULT_RERANKER_MODELS: Record<string, string> = {
  ...RERANKER_DEFAULT_MODELS,
  self_hosted: "dengcao/Qwen3-Reranker-8B:Q5_K_M",
};

interface SearchSettingsSectionProps {
  contextId: string;
  /**
   * #3091: the context stores conversation turns. The user facts lane and the
   * user-fact mark cannot be turned off then (the server refuses it), so both
   * controls are locked with a hint.
   */
  storeTurnsEnabled?: boolean;
  /**
   * #3245: the context's fields the experimental Sleep jobs' state
   * (`sleep_jobs_state`) is read from, saved by the context settings above
   * this section. The config is read again when one of them changes.
   */
  sleepMode?: SleepMode;
  isPrivate?: boolean;
  isPublic?: boolean;
}

/** #3245: the page's visit to one context, and its config reads and writes. */
interface ConfigVisit {
  contextId: string;
  value: number;
  inFlight: number;
  rereadOwed: boolean;
}

/**
 * #3245: ends a config read or write of `visit`; true when an owed reread is
 * to start now (the last one of the visit the page still shows ended).
 */
function endConfigOp(visit: ConfigVisit, current: ConfigVisit): boolean {
  visit.inFlight--;
  if (visit !== current || visit.inFlight > 0 || !visit.rereadOwed)
    return false;
  visit.rereadOwed = false;
  return true;
}

export function SearchSettingsSection({
  contextId,
  storeTurnsEnabled = false,
  sleepMode,
  isPrivate,
  isPublic,
}: SearchSettingsSectionProps) {
  const t = useTranslations("searchSettings");
  const tStoreTurns = useTranslations("contexts.storeTurns");
  const tJobs = useTranslations("sleepJobs");
  const tCommon = useTranslations("common");
  const format = useFormatter();

  const [config, setConfig] = useState<ContextSearchConfig | null>(null);
  const [editedConfig, setEditedConfig] = useState<StagedEdits>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [externalKeys, setExternalKeys] = useState<ExternalAPIKey[]>([]);
  // Whether the external-keys list actually loaded. GET /external-keys is
  // workspace-owner-only, so it 403s for a non-owner editing this config even
  // when BYOK is on — in which case we must NOT assert a provider is
  // unavailable (Copilot review). Only a successful load makes key presence
  // "known".
  const [externalKeysLoaded, setExternalKeysLoaded] = useState(false);
  const [selfHostedReachable, setSelfHostedReachable] = useState(false);
  // #2104: the content chunk confirmation. The target is kept apart from
  // `open` so the dialog keeps its wording through the close animation.
  const [chunkDialogOpen, setChunkDialogOpen] = useState(false);
  const [chunkTarget, setChunkTarget] = useState(false);
  // #2159: a switch change being saved — the switch shows the target while the
  // PUT is in flight and falls back to the stored value if it fails.
  const [pendingToggle, setPendingToggle] = useState<{
    field: ToggleField;
    value: boolean;
  } | null>(null);
  const { toast } = useToast();
  // Issue #1167: with BYOK off no new key can be added, so the "configure
  // reranker keys" CTA would point at a page without an Add button — skip the
  // key probe and the CTA. (The list route itself still answers for the owner;
  // this component simply has no use for the answer then.)
  const systemFeatures = useSystemFeatures();
  const byokEnabled = systemFeatures?.byok === true;
  // #3393: the two ways to rerank, each on its own. An older backend omits
  // both flags: unknown, and the card reads as before. `reranker_keys: false`
  // with BYOK on: keys can be stored, but none for a reranker, and recalls
  // ignore a stored one, so there is no key to look for and none to add.
  const platformReranker = systemFeatures?.platform_reranker;
  // The telemetry answers for the self-hosted backend, which may serve
  // embeddings only; the flag says whether there is a reranker.
  const selfHostedAvailable = selfHostedReachable && platformReranker !== false;
  const rerankerKeysRefused =
    byokEnabled && systemFeatures?.reranker_keys === false;
  // #1572: the deployment default new contexts get, and whether the deployment
  // reranks at all. Both `null`/undefined while /system/info is in flight (and
  // `search_defaults` is absent on older backends) — render the plain copy then.
  const systemInfo = useSystemInfo();
  const searchDefaults = systemInfo?.search_defaults ?? null;
  // #1645: one gate for the reranker — the tier matrix's `reranking` and the
  // deployment's `reranking` flag. The flag keeps #1580's polarity (in
  // GATE_SPECS, `whenAbsent: true`): only an explicit false hides the card —
  // loading and older backends (no flag) keep it. Hidden, not greyed out: a
  // deployment that does not offer reranking has nothing for a workspace
  // owner to configure. `pending` keeps the controls inert and the upsell
  // unsaid until both the matrix and /system/info have answered.
  const rerank = useFeatureGate("reranking");
  const rerankingDisabledByDeployment = rerank.state === "deployment";
  // #2159: only a value that differs from the stored one is unsaved, so
  // typing a field back to its saved value clears the bar. Numbers compare
  // with a tolerance, and the BM25 weight follows the semantic weight it is
  // derived from (it is rounded to two places, a stored 0.667 is not).
  const differs = (key: StagedField): boolean => {
    if (!config) return false;
    const edited = editedConfig[key];
    if (edited === undefined) return false;
    const stored = config[key];
    // A staged NaN (#3245: a cap the input could not parse) differs.
    return typeof edited === "number" && typeof stored === "number"
      ? !(Math.abs(edited - stored) <= 1e-6)
      : edited !== stored;
  };
  const dirtyFields: StagedField[] = STAGED_FIELDS.filter((key) =>
    key === "bm25_weight" ? differs("semantic_weight") : differs(key),
  );
  const isDirty = dirtyFields.length > 0;
  const fusionDirty = dirtyFields.includes("fusion");
  const userFactsDirty = dirtyFields.includes("user_facts_lane");
  const userFactMarkDirty = dirtyFields.includes("user_fact_mark");
  const laneRowsDirty = dirtyFields.includes("user_facts_lane_rows");
  const laneCharsDirty = dirtyFields.includes("user_facts_lane_chars");
  const pickerDirty = dirtyFields.includes("sleep_lane_picker");
  const questionsDirty = dirtyFields.includes("sleep_lane_questions");
  const bundlesDirty = dirtyFields.includes("sleep_topic_bundles");
  // #3245: a typed cap is staged as typed (clamping while typing would turn a
  // "5" on its way to 500 into 500), so Save waits for a valid one.
  const laneRowsInvalid = capOutOfRange(
    "user_facts_lane_rows",
    editedConfig.user_facts_lane_rows,
  );
  const laneCharsInvalid = capOutOfRange(
    "user_facts_lane_chars",
    editedConfig.user_facts_lane_chars,
  );
  const capsInvalid = laneRowsInvalid || laneCharsInvalid;

  const providerLabel = (provider: string) =>
    isRerankerKeyProvider(provider)
      ? RERANKER_PROVIDER_LABELS[provider]
      : t("selfHostedLocal");

  const loadExternalKeys = useCallback(async () => {
    try {
      const keys = await listExternalAPIKeys();
      setExternalKeys(keys.filter((k) => k.enabled));
      setExternalKeysLoaded(true);
    } catch {
      // 403 (non-owner) / network — key presence stays unknown.
      setExternalKeys([]);
      setExternalKeysLoaded(false);
    }
  }, []);

  const loadTelemetry = useCallback(async () => {
    try {
      const telemetry = await apiClient.get<TelemetryResponse>(
        "/api/v1/system/telemetry",
      );
      setSelfHostedReachable(telemetry.services?.self_hosted?.status === "ok");
    } catch {
      setSelfHostedReachable(false);
    }
  }, []);

  // #3245: read the config again for the Sleep jobs' state, which the server
  // computes from outside this form (the context's Sleep mode and privacy).
  // The answer is taken whole as the stored config (one row: switches, state
  // and weights agree), keeping the staged edits, unless since this reread
  // started the page moved to another context (a visit replaced on every
  // move tells A, B, A apart), a newer reread started, or a save, a switch,
  // a Discard or a load started (`configInvalidations`; a switch bumps it
  // again when its write answers). Then it is dropped: a row read before a
  // save would put the pre-save values back.
  //
  // A reread dropped for a newer reread that has not been applied, or for a
  // read or write that started, is owed: when the last config read or write
  // of the visit ends (whichever way), one fresh reread starts, since the
  // operation that dropped it may have failed or read an older state. A
  // reread that fails owes nothing.
  const contextGeneration = useRef<ConfigVisit>({
    contextId,
    value: 0,
    inFlight: 0,
    rereadOwed: false,
  });
  useEffect(() => {
    if (contextGeneration.current.contextId === contextId) return;
    contextGeneration.current = {
      contextId,
      value: contextGeneration.current.value + 1,
      inFlight: 0,
      rereadOwed: false,
    };
  }, [contextId]);
  const configInvalidations = useRef(0);
  const rereadsStarted = useRef(0);
  const rereadApplied = useRef(0);
  const rereadConfig = useCallback(async (): Promise<void> => {
    if (!contextId) return;
    // An owed reread runs as the next pass.
    for (;;) {
      const generation = contextGeneration.current;
      // A callback from before the page moved (or the move not yet recorded).
      if (generation.contextId !== contextId) return;
      const started = ++rereadsStarted.current;
      const invalidations = configInvalidations.current;
      generation.inFlight++;
      // Silent on failure: the card keeps the state it showed.
      const data = await getContextSearchConfig(contextId).catch(() => null);
      if (data && contextGeneration.current.value === generation.value) {
        if (
          rereadsStarted.current === started &&
          configInvalidations.current === invalidations
        ) {
          rereadApplied.current = started;
          generation.rereadOwed = false;
          setConfig(data);
        } else if (rereadApplied.current !== rereadsStarted.current) {
          generation.rereadOwed = true;
        }
      }
      if (!endConfigOp(generation, contextGeneration.current)) return;
    }
  }, [contextId]);

  const loadConfig = useCallback(async () => {
    if (!contextId) return;
    configInvalidations.current++;
    const visit = contextGeneration.current;
    visit.inFlight++;

    try {
      setLoading(true);
      setError(null);
      const data = await getContextSearchConfig(contextId);
      setConfig(data);
      setEditedConfig({});
    } catch (err: unknown) {
      const errorMsg = err instanceof Error ? err.message : t("errorLoad");
      setError(errorMsg);
      toast({
        title: tCommon("error"),
        description: errorMsg,
        variant: "destructive",
      });
    } finally {
      setLoading(false);
      if (endConfigOp(visit, contextGeneration.current)) void rereadConfig();
    }
  }, [contextId, t, tCommon, toast, rereadConfig]);

  const refreshConfig = useCallback(async () => {
    if (!contextId) return;
    configInvalidations.current++;
    const visit = contextGeneration.current;
    visit.inFlight++;
    try {
      const data = await getContextSearchConfig(contextId);
      setConfig(data);
      setEditedConfig({});
    } catch {
      // Silent refresh
    } finally {
      if (endConfigOp(visit, contextGeneration.current)) void rereadConfig();
    }
  }, [contextId, rereadConfig]);

  useEffect(() => {
    Promise.all([loadConfig(), loadTelemetry()]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [contextId]);

  // #3091: turning store_turns on turns the lane on server-side; read the
  // config again on that transition so the switch shows it.
  const storeTurnsWasEnabled = useRef(storeTurnsEnabled);
  useEffect(() => {
    if (storeTurnsEnabled && !storeTurnsWasEnabled.current) void refreshConfig();
    storeTurnsWasEnabled.current = storeTurnsEnabled;
  }, [storeTurnsEnabled, refreshConfig]);

  // ── #3245: the experimental Sleep jobs ──
  // Shown where the server reports the switches and their state, and either
  // the deployment runs the jobs (an older backend omits the flag: off), a
  // switch is stored on (it then reads `deployment_off`), or the card was
  // shown for this context since the page opened it (until the person
  // leaves the page or it moves to another context). All of it is read from
  // the loaded config: a context that never used the jobs costs no request.
  // On a deployment that does not run the jobs the lane routes still work:
  // the picks Sleep made are reversible from this screen while the card is
  // shown (so after the last switch is saved off, until the person leaves),
  // and over the REST route (`POST .../lane-decisions/revert`) otherwise. A
  // switch stored on can be turned off here and none turned on (see
  // `deploymentOff` below).
  const deploymentRunsJobs = systemFeatures?.sleep_experimental_jobs === true;
  // /system/info loaded and says the deployment does not run the jobs. Not
  // while it loads, nor after it failed (its features then read `{}`): a
  // transport failure says nothing of the deployment switch.
  const deploymentSaysJobsOff =
    systemInfo !== null &&
    !isSystemInfoUnavailable(systemInfo) &&
    !deploymentRunsJobs;
  const sleepJobsReported =
    config !== null &&
    config.sleep_jobs_state !== undefined &&
    (config.sleep_lane_picker !== undefined ||
      config.sleep_lane_questions !== undefined ||
      config.sleep_topic_bundles !== undefined);
  const sleepJobsStoredOn =
    config !== null &&
    (config.sleep_lane_picker === true ||
      config.sleep_lane_questions === true ||
      config.sleep_topic_bundles === "timeline" ||
      config.sleep_topic_bundles === "qa" ||
      Object.values(config.sleep_jobs_state ?? {}).includes("deployment_off"));
  // The context the card was shown for (another context's id once the page
  // moves on, which resets it). Set while rendering, from the config of
  // this context only, so no effect runs for it.
  const [sleepJobsShownFor, setSleepJobsShownFor] = useState<string | null>(
    null,
  );
  const sleepJobsShown =
    sleepJobsReported &&
    (deploymentRunsJobs ||
      sleepJobsStoredOn ||
      sleepJobsShownFor === contextId);
  if (
    sleepJobsShown &&
    sleepJobsShownFor !== contextId &&
    config?.context_id === contextId
  )
    setSleepJobsShownFor(contextId);

  // #3245: the server says whether the caller may change the lane settings
  // (an older backend omits the flag: as before, they are offered). Where it
  // says no, an edit staged before (the caller lost the role since) is
  // dropped while rendering, so nothing shows it, marks it unsaved or sends it.
  const laneSettingsLocked = config?.lane_settings_can_change === false;
  if (
    laneSettingsLocked &&
    LANE_SETTING_FIELDS.some((field) => editedConfig[field] !== undefined)
  )
    setEditedConfig(withoutLaneSettings(editedConfig));

  // #3245: the jobs' state reads the context's Sleep mode and privacy, which
  // the context settings above save. While the card is shown, read the
  // config again when one of them changes (the staged edits are kept); a
  // new context is read by the load above.
  const sleepJobsInputs = `${sleepMode}|${isPrivate}|${isPublic}`;
  const sleepJobsInputsWere = useRef({ contextId, inputs: sleepJobsInputs });
  useEffect(() => {
    const was = sleepJobsInputsWere.current;
    sleepJobsInputsWere.current = { contextId, inputs: sleepJobsInputs };
    if (was.contextId !== contextId || was.inputs === sleepJobsInputs) return;
    if (sleepJobsShown) void rereadConfig();
  }, [contextId, sleepJobsInputs, sleepJobsShown, rereadConfig]);

  // Issue #1167: probe external keys only once the byok flag resolves enabled
  // (kept out of the effect above so a late flag resolution doesn't re-fire
  // the config/telemetry loads). #1580: the keys only feed the reranker card,
  // so skip the probe when the deployment does not rerank.
  useEffect(() => {
    if (byokEnabled && !rerankerKeysRefused && !rerankingDisabledByDeployment)
      loadExternalKeys();
  }, [
    byokEnabled,
    rerankerKeysRefused,
    rerankingDisabledByDeployment,
    loadExternalKeys,
  ]);

  const handleSave = useCallback(async () => {
    if (!contextId || !config || !isDirty || capsInvalid) return;
    configInvalidations.current++;
    const visit = contextGeneration.current;
    visit.inFlight++;

    try {
      setSaving(true);
      setError(null);

      // The six required fields: the content chunk flag is optional on the
      // server and saved by its own switch (#2159).
      // #2980: the fusion only when it changed (a backend that predates it
      // never reports one, so nothing is sent there).
      const updateData: ContextSearchConfigUpdate = {
        semantic_weight: editedConfig.semantic_weight ?? config.semantic_weight,
        bm25_weight: editedConfig.bm25_weight ?? config.bm25_weight,
        fetch_factor: editedConfig.fetch_factor ?? config.fetch_factor,
        use_rerank: editedConfig.use_rerank ?? config.use_rerank,
        reranker_provider:
          editedConfig.reranker_provider ?? config.reranker_provider,
        reranker_model: editedConfig.reranker_model ?? config.reranker_model,
        ...(config.fusion !== undefined &&
        editedConfig.fusion !== undefined &&
        editedConfig.fusion !== config.fusion
          ? { fusion: editedConfig.fusion }
          : {}),
        // #3014: the user facts lane only when it changed, likewise.
        ...(config.user_facts_lane !== undefined &&
        editedConfig.user_facts_lane !== undefined &&
        editedConfig.user_facts_lane !== config.user_facts_lane
          ? { user_facts_lane: editedConfig.user_facts_lane }
          : {}),
        // #3095: the user-fact mark setting only when it changed, likewise.
        ...(config.user_fact_mark !== undefined &&
        editedConfig.user_fact_mark !== undefined &&
        editedConfig.user_fact_mark !== config.user_fact_mark
          ? { user_fact_mark: editedConfig.user_fact_mark }
          : {}),
        // #3245: the lane's caps only when they changed; a staged null (an
        // emptied input) is sent and clears the cap.
        ...(config.user_facts_lane_rows !== undefined &&
        editedConfig.user_facts_lane_rows !== undefined &&
        editedConfig.user_facts_lane_rows !== config.user_facts_lane_rows
          ? { user_facts_lane_rows: editedConfig.user_facts_lane_rows }
          : {}),
        ...(config.user_facts_lane_chars !== undefined &&
        editedConfig.user_facts_lane_chars !== undefined &&
        editedConfig.user_facts_lane_chars !== config.user_facts_lane_chars
          ? { user_facts_lane_chars: editedConfig.user_facts_lane_chars }
          : {}),
        // #3245: the experimental Sleep jobs only when they changed. A
        // stored `qa` cannot be staged, so it is never sent back.
        ...(config.sleep_lane_picker !== undefined &&
        editedConfig.sleep_lane_picker !== undefined &&
        editedConfig.sleep_lane_picker !== config.sleep_lane_picker
          ? { sleep_lane_picker: editedConfig.sleep_lane_picker }
          : {}),
        ...(config.sleep_lane_questions !== undefined &&
        editedConfig.sleep_lane_questions !== undefined &&
        editedConfig.sleep_lane_questions !== config.sleep_lane_questions
          ? { sleep_lane_questions: editedConfig.sleep_lane_questions }
          : {}),
        ...(config.sleep_topic_bundles !== undefined &&
        editedConfig.sleep_topic_bundles !== undefined &&
        editedConfig.sleep_topic_bundles !== config.sleep_topic_bundles
          ? { sleep_topic_bundles: editedConfig.sleep_topic_bundles }
          : {}),
      };
      // #3245: a caller who may not change the lane settings sends none of
      // them (none is staged then, see above), so the rest of the form saves.
      if (laneSettingsLocked)
        for (const field of LANE_SETTING_FIELDS) delete updateData[field];

      const saved = await updateContextSearchConfig(contextId, updateData);
      // #3095: a server older than the field answers 200 and drops it.
      const markNotStored =
        updateData.user_fact_mark !== undefined &&
        saved?.user_fact_mark !== updateData.user_fact_mark;
      toast(
        markNotStored
          ? {
              title: tCommon("error"),
              description: t("userFactsLane.markNotStored"),
              variant: "destructive",
            }
          : { title: tCommon("success"), description: t("configSaved") },
      );
      await refreshConfig();
    } catch (err: unknown) {
      const errorMsg = err instanceof Error ? err.message : t("errorSave");
      setError(errorMsg);
      toast({
        title: tCommon("error"),
        description: errorMsg,
        variant: "destructive",
      });
    } finally {
      setSaving(false);
      if (endConfigOp(visit, contextGeneration.current)) void rereadConfig();
    }
  }, [
    contextId,
    config,
    isDirty,
    capsInvalid,
    editedConfig,
    laneSettingsLocked,
    t,
    tCommon,
    toast,
    refreshConfig,
    rereadConfig,
  ]);

  /**
   * #2159: a confirmed switch change is saved at once, on its own.
   *
   * The PUT schema requires the six staged fields, so the body carries them
   * at their STORED values from `config` — never the staged edits, which
   * would otherwise be saved by a click that did not ask for it — plus the
   * one changed flag. Sending a stored value is a no-op on the server. The
   * staged edits stay staged.
   */
  const saveToggle = async (field: ToggleField, value: boolean) => {
    if (!contextId || !config) return;
    configInvalidations.current++;
    const visit = contextGeneration.current;
    visit.inFlight++;
    setPendingToggle({ field, value });
    try {
      // Read the stored values right before writing them back, so a change
      // made elsewhere since this page loaded (another tab, MCP) is not
      // undone by this click.
      const stored = await getContextSearchConfig(contextId);
      const body: ContextSearchConfigUpdate = {
        semantic_weight: stored.semantic_weight,
        bm25_weight: stored.bm25_weight,
        fetch_factor: stored.fetch_factor,
        use_rerank: stored.use_rerank,
        reranker_provider: stored.reranker_provider,
        reranker_model: stored.reranker_model,
        [field]: value,
      };
      // The PUT answers with the whole config (effective state, backfill
      // queue), so the card shows the saved state without another read.
      const saved = await updateContextSearchConfig(contextId, body);
      // #3245: a reread started while the write was in flight is dropped.
      configInvalidations.current++;
      setConfig(saved);
      toast({ title: tCommon("success"), description: t("configSaved") });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : t("errorSave"),
        variant: "destructive",
      });
      // Re-read for the reason the card shows after a refusal (403 FEAT-001
      // plan / 429 QUOTA-001 cap / 403 AUTH-101 role). The staged edits are
      // kept.
      try {
        const current = await getContextSearchConfig(contextId);
        configInvalidations.current++;
        setConfig(current);
      } catch {
        // Silent: the stored flag still shows; the failure was toasted above.
      }
    } finally {
      setPendingToggle(null);
      if (endConfigOp(visit, contextGeneration.current)) void rereadConfig();
    }
  };

  const handleWeightChange = (semantic: number) => {
    if (isNaN(semantic)) return;
    const clamped = Math.max(0, Math.min(1, semantic));
    setEditedConfig({
      ...editedConfig,
      semantic_weight: clamped,
      bm25_weight: parseFloat((1.0 - clamped).toFixed(2)),
    });
  };

  /**
   * #2983: a purpose stages its weights and fusion through the same staging
   * a manual edit uses, so Save and Discard work unchanged. Custom is not a
   * choice (the select shows it for values that match no purpose). A backend
   * that predates the fusion setting gets the weights only.
   */
  const handlePurposeChange = (purpose: PresetSearchPurpose) => {
    if (!config) return;
    const preset = SEARCH_PURPOSE_PRESETS[purpose];
    setEditedConfig({
      ...editedConfig,
      semantic_weight: preset.semantic_weight,
      bm25_weight: preset.bm25_weight,
      ...(config.fusion !== undefined ? { fusion: preset.fusion } : {}),
    });
  };

  const handleProviderChange = (
    provider: "voyage" | "cohere" | "self_hosted",
  ) => {
    setEditedConfig({
      ...editedConfig,
      reranker_provider: provider,
      // #1572: picking the deployment's default provider preselects the model
      // the deployment actually serves (e.g. a vLLM served-model-name the
      // static list below cannot know).
      reranker_model:
        searchDefaults && provider === searchDefaults.reranker_provider
          ? searchDefaults.reranker_model
          : DEFAULT_RERANKER_MODELS[provider],
    });
  };

  const getCurrentValue = <K extends StagedField>(
    key: K,
  ): ContextSearchConfig[K] => {
    return (
      (editedConfig[key] as ContextSearchConfig[K] | undefined) ??
      (config?.[key] as ContextSearchConfig[K])
    );
  };

  // #3245: a staged null (an emptied cap) is a value, so `getCurrentValue`
  // (which falls back on `??`) cannot read the caps.
  const capValue = (key: LaneCapField): number | null =>
    editedConfig[key] !== undefined
      ? (editedConfig[key] ?? null)
      : (config?.[key] ?? null);

  // Text a number input cannot parse ("20,000", "10k", "5e") reads as an
  // empty value with `validity.badInput` set: it is staged as NaN (invalid,
  // so Save waits), not as an emptied field, which clears the cap. Read on
  // `input` too: React's onChange skips an event whose value stays "" (such
  // text typed into an empty field, or the field emptied after it).
  const handleCapInput = (key: LaneCapField, input: HTMLInputElement) => {
    const trimmed = input.value.trim();
    setEditedConfig({
      ...editedConfig,
      [key]:
        input.validity?.badInput === true
          ? Number.NaN
          : trimmed === ""
            ? null
            : Number(trimmed),
    });
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12">
        <div className="h-8 w-8 animate-spin rounded-full border-4 border-brand-green-200 border-t-brand-green-600" />
      </div>
    );
  }

  if (!config) {
    return (
      <Alert variant="destructive">
        <AlertCircle className="h-4 w-4" />
        <AlertDescription>{error || t("failedToLoad")}</AlertDescription>
      </Alert>
    );
  }

  // #3393: the config names the provider of the usable key to everyone who can
  // open this card; the key list answers only the workspace owner. Its null is
  // not proof of "no key" (the server could not tell), so only a loaded list is.
  const hasVoyageKey =
    config.reranker_key_provider === "voyage" ||
    externalKeys.some(
      (k) => k.provider.toLowerCase() === "voyage" && k.enabled,
    );
  const hasCohereKey =
    config.reranker_key_provider === "cohere" ||
    externalKeys.some(
      (k) => k.provider.toLowerCase() === "cohere" && k.enabled,
    );
  // Issue #1167 / v0.42 review #0: we can only assert a voyage/cohere provider
  // is "unavailable" when the external-keys list actually loaded. It does NOT
  // load when BYOK is off (we skip the probe) OR for a non-owner editing this
  // config (GET /external-keys is owner-only → 403) — in both cases the backend may
  // still resolve a stored key, so treating the provider as unavailable would
  // wrongly disable Save (and the "turn rerank off" control). self_hosted
  // availability is independent (telemetry-derived).
  const externalKeysKnown = externalKeysLoaded || rerankerKeysRefused;
  const hasAnyRerankerAvailable =
    !externalKeysKnown || hasVoyageKey || hasCohereKey || selfHostedAvailable;
  // #1572: no "configure keys" CTA when BYOK is off (#1167) OR the deployment
  // default is the keyless self_hosted reranker and it is reachable — there is
  // nothing to configure in either case.
  const keylessDefault =
    searchDefaults?.reranker_provider === "self_hosted" && selfHostedAvailable;
  const showConfigureKeysCta =
    byokEnabled && !rerankerKeysRefused && !keylessDefault;
  // #3393: a self-hosted default is no default where the deployment has no
  // reranker of its own.
  const shownRerankerDefaults =
    searchDefaults?.reranker_provider === "self_hosted" &&
    platformReranker === false
      ? null
      : searchDefaults;
  const controlsDisabled =
    rerank.state !== "allowed" || !hasAnyRerankerAvailable;
  // A context can still store the self-hosted reranker of a deployment that
  // has none. The server accepts the stored values back and reranking can be
  // turned off, so neither waits for an API key.
  const storesMissingReranker =
    platformReranker === false &&
    config.use_rerank &&
    config.reranker_provider === "self_hosted";
  const rerankSwitchDisabled =
    controlsDisabled &&
    !(storesMissingReranker && rerank.state === "allowed");

  const currentProvider = getCurrentValue("reranker_provider");
  const currentModel = getCurrentValue("reranker_model");
  const availableModels = [
    ...(currentProvider === "voyage"
      ? VOYAGE_MODELS
      : currentProvider === "self_hosted"
        ? SELF_HOSTED_MODELS
        : COHERE_MODELS),
  ];
  if (currentModel && !availableModels.some((m) => m.value === currentModel)) {
    // A deployment-default (or hand-set) model the static list doesn't know —
    // keep it selectable instead of rendering an empty select (#1572).
    availableModels.push({ value: currentModel, label: currentModel });
  }

  const selectedProviderUnavailable =
    (externalKeysKnown && currentProvider === "voyage" && !hasVoyageKey) ||
    (externalKeysKnown && currentProvider === "cohere" && !hasCohereKey) ||
    (currentProvider === "self_hosted" && !selfHostedAvailable);

  const useRerank = getCurrentValue("use_rerank");
  const rerankerDirty =
    dirtyFields.includes("use_rerank") ||
    dirtyFields.includes("reranker_provider") ||
    dirtyFields.includes("reranker_model");
  // #1580: with the card hidden the provider can be neither seen nor fixed,
  // and the deployment never calls it — don't block saving the other settings.
  const cannotSave =
    !rerankingDisabledByDeployment &&
    isDirty &&
    useRerank &&
    selectedProviderUnavailable &&
    !(storesMissingReranker && !rerankerDirty);

  // ── #2104: content chunk vectors ──
  // Every answer is the server's (GET search-config, #2091 / #2103): the
  // plan gate applies only where the deployment turns it on, so the tier
  // matrix is not consulted here. A backend predating the fields omits
  // `content_chunks_enabled` and the card is not rendered. A backend
  // between #2042 and #2091 sends the flag without `content_chunks_can_change`
  // and would show the owner a disabled switch, so the card needs both (#2119).
  const chunksShown =
    config.content_chunks_enabled !== undefined &&
    config.content_chunks_can_change !== undefined;
  const storedChunks = config.content_chunks_enabled === true;
  const currentChunks =
    pendingToggle?.field === "content_chunks_enabled"
      ? pendingToggle.value
      : storedChunks;
  const chunksCanChange = config.content_chunks_can_change === true;
  const chunksReason = config.content_chunks_disabled_reason ?? null;
  const chunksInUse = config.content_chunks_in_use ?? 0;
  const chunksLimit = config.content_chunks_limit ?? 0;
  // Stored on but not acted on (plan or cap, #2103); the chunk vectors are
  // kept. A backend without the field is taken at the stored value.
  const chunksInactive =
    storedChunks && config.content_chunks_effective === false;
  const chunksInactiveForPlan =
    chunksInactive && (chunksReason === "plan" || chunksReason === "cap");
  // A backend predating #2103 computes can_change from the owner rule alone,
  // so a store without chunk vectors (LanceDB) must block turning it on here.
  const chunksUnsupportedOn =
    !storedChunks && config.content_chunks_supported === false;
  const chunksSwitchBlocked = !chunksCanChange || chunksUnsupportedOn;
  // The reason shown under the switch: why it is disabled, or why a stored
  // flag is inactive when the inactive note does not already say it (e.g.
  // unsupported). A reason the note explains leaves only the role to say; a
  // backend predating the reason field could only refuse on role or store.
  const fallbackReason: ContentChunksDisabledReason | null =
    config.content_chunks_supported === false ? "unsupported" : null;
  const chunksBlockedReason: ContentChunksDisabledReason | null =
    chunksSwitchBlocked
      ? chunksInactiveForPlan
        ? "permission"
        : (chunksReason ?? fallbackReason ?? "permission")
      : chunksInactive && !chunksInactiveForPlan
        ? (chunksReason ?? fallbackReason)
        : null;
  const chunksBackfillPending = config.content_chunks_backfill_pending ?? 0;

  // Literal keys on purpose: the message-orphan scan (parity.test.ts) reads
  // a computed key as a reference to the whole namespace.
  const chunkReasonText = (reason: ContentChunksDisabledReason) => {
    switch (reason) {
      case "plan":
        return t("contentChunks.reasonPlan");
      case "cap":
        return t("contentChunks.reasonCap", {
          inUse: chunksInUse,
          limit: chunksLimit,
        });
      case "unsupported":
        return t("contentChunks.reasonUnsupported");
      case "permission":
        return t("contentChunks.reasonPermission");
    }
  };

  const handleChunksToggle = (checked: boolean) => {
    if (checked === storedChunks) return;
    setChunkTarget(checked);
    setChunkDialogOpen(true);
  };

  const confirmChunksToggle = () => {
    setChunkDialogOpen(false);
    void saveToggle("content_chunks_enabled", chunkTarget);
  };

  // ── #2159: what the save bar and the card badges say is unsaved ──
  const weightsDirty =
    dirtyFields.includes("semantic_weight") ||
    dirtyFields.includes("bm25_weight");
  const fetchFactorDirty = dirtyFields.includes("fetch_factor");
  const dirtyNames = [
    ...(weightsDirty ? [t("unsavedFieldSemanticWeight")] : []),
    ...(fetchFactorDirty ? [t("unsavedFieldFetchFactor")] : []),
    ...(rerankerDirty ? [t("unsavedFieldReranker")] : []),
    ...(fusionDirty ? [t("unsavedFieldFusion")] : []),
    ...(userFactsDirty ? [t("unsavedFieldUserFacts")] : []),
    ...(userFactMarkDirty ? [t("unsavedFieldUserFactMark")] : []),
    ...(laneRowsDirty ? [t("unsavedFieldLaneRows")] : []),
    ...(laneCharsDirty ? [t("unsavedFieldLaneChars")] : []),
    ...(pickerDirty ? [tJobs("unsaved.picker")] : []),
    ...(questionsDirty ? [tJobs("unsaved.questions")] : []),
    ...(bundlesDirty ? [tJobs("unsaved.bundles")] : []),
  ];
  // #2980: what `auto` resolves to now (server-computed for the stored
  // config), named only while the stored choice is auto and neither the
  // weights nor the fusion have unsaved edits (the stored value says nothing
  // about staged ones).
  const effectiveFusionLabel =
    config?.fusion_effective === "rrf"
      ? t("fusion.effectiveRrf")
      : config?.fusion_effective === "keyword_floor"
        ? t("fusion.effectiveKeywordFloor")
        : config?.fusion_effective === "weighted"
          ? t("fusion.effectiveWeighted")
          : null;
  const autoFusionLabel =
    config?.fusion === "auto" &&
    effectiveFusionLabel !== null &&
    !weightsDirty &&
    !fusionDirty
      ? t("fusion.autoCurrent", { effective: effectiveFusionLabel })
      : t("fusion.auto");
  const unsavedBadge = (
    <Badge
      variant="outline"
      className="border-amber-500 text-amber-700 dark:text-amber-400"
    >
      {t("unsavedBadge")}
    </Badge>
  );
  // A toggle save and a staged-fields save must not race: the toggle body
  // carries the stored values, which would undo a save landing first.
  const toggleSaving = pendingToggle !== null;

  // #3245: one cap input with its helper, and an error line while the typed
  // value is out of range (tied to the input by aria-describedby).
  const renderCapInput = (
    key: LaneCapField,
    label: string,
    help: string,
    placeholder: string,
    invalid: boolean,
    error: string,
  ) => {
    const value = capValue(key);
    const helpId = `${key}-help`;
    const errorId = `${key}-error`;
    return (
      <div className="space-y-2 pl-4">
        <Label htmlFor={key}>{label}</Label>
        <Input
          id={key}
          type="number"
          inputMode="numeric"
          step="1"
          min={LANE_CAPS[key].min}
          max={LANE_CAPS[key].max}
          value={value === null || Number.isNaN(value) ? "" : value}
          placeholder={placeholder}
          onChange={(e) => handleCapInput(key, e.currentTarget)}
          onInput={(e) => handleCapInput(key, e.currentTarget)}
          disabled={saving || laneSettingsLocked}
          aria-invalid={invalid || undefined}
          aria-describedby={invalid ? `${helpId} ${errorId}` : helpId}
          className="max-w-[12rem] font-mono"
        />
        <p id={helpId} className="text-sm text-muted-foreground">
          {help}
        </p>
        {invalid && (
          <p id={errorId} className="text-sm text-destructive">
            {error}
          </p>
        )}
      </div>
    );
  };

  const getProviderDescription = () => {
    if (selfHostedAvailable && hasVoyageKey && hasCohereKey)
      return t("allProvidersAvailable");
    if (selfHostedAvailable && hasVoyageKey) return t("selfHostedAndVoyage");
    if (selfHostedAvailable && hasCohereKey) return t("selfHostedAndCohere");
    if (selfHostedAvailable) return t("selfHostedOnly");
    if (hasVoyageKey && hasCohereKey) return t("bothAvailable");
    if (hasVoyageKey) return t("voyageConfigured");
    if (hasCohereKey) return t("cohereConfigured");
    return "";
  };

  const renderApiProviderItem = (
    value: string,
    label: string,
    hasKey: boolean,
  ) => (
    <SelectItem value={value} disabled={!hasKey}>
      <span className="flex items-center gap-2">
        {label}
        <Badge
          variant="outline"
          className={cn(
            "ml-1 text-xs",
            hasKey
              ? "border-green-500 text-green-700 dark:text-green-400"
              : "text-muted-foreground",
          )}
        >
          {hasKey ? t("apiKeyConfigured") : t("apiKeyRequired")}
        </Badge>
      </span>
    </SelectItem>
  );

  // #3393: what recalls of this context do now (the stored config).
  const externalRerankerNotice = config.external_reranker_provider ? (
    <ExternalRerankerNotice provider={config.external_reranker_provider} />
  ) : null;

  return (
    <>
      {/* #2159: bottom padding while the bar shows, so at the end of the
          section the bar sits below the last card instead of on it. */}
      <div className={cn("space-y-6", isDirty && "pb-4")}>
        {error && (
          <Alert variant="destructive">
            <AlertCircle className="h-4 w-4" />
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}

        {/* Hybrid Search Weights */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Settings className="h-5 w-5" />
              {t("hybridSearchWeights")}
              {(weightsDirty || fetchFactorDirty || fusionDirty) &&
                unsavedBadge}
            </CardTitle>
            <CardDescription>{t("hybridSearchWeightsDesc")}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            {/* #2983: the purpose of the CURRENT values (staged, else
                stored); not stored itself. */}
            <SearchPurposeSelect
              id="search_purpose"
              value={matchSearchPurpose({
                semantic_weight: getCurrentValue("semantic_weight"),
                bm25_weight: getCurrentValue("bm25_weight"),
                fusion:
                  config.fusion !== undefined
                    ? getCurrentValue("fusion")
                    : undefined,
              })}
              purposes={PRESET_SEARCH_PURPOSES}
              withCustom
              onChange={handlePurposeChange}
              hint={t("purpose.settingsHint")}
            />

            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <Label htmlFor="semantic_weight">
                  {t("semanticWeightLabel")}
                </Label>
                <Badge variant="outline">
                  {getCurrentValue("semantic_weight")?.toFixed(2)}
                </Badge>
              </div>
              <Input
                id="semantic_weight"
                type="number"
                step="0.1"
                min="0"
                max="1"
                value={getCurrentValue("semantic_weight")}
                onChange={(e) => handleWeightChange(parseFloat(e.target.value))}
                className="font-mono"
              />
              <p className="text-sm text-muted-foreground">
                {t("semanticWeightDesc")}
              </p>
            </div>

            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <Label htmlFor="bm25_weight">{t("bm25WeightLabel")}</Label>
                <Badge variant="secondary">
                  {getCurrentValue("bm25_weight")?.toFixed(2)}
                </Badge>
              </div>
              <Input
                id="bm25_weight"
                type="number"
                value={getCurrentValue("bm25_weight")?.toFixed(2)}
                disabled
                className="font-mono bg-muted"
              />
              <p className="text-sm text-muted-foreground">
                {t("bm25WeightDesc")}
              </p>
            </div>

            {/* #2980: shown only by a backend that reports the setting. */}
            {config?.fusion !== undefined && (
              <div className="space-y-3">
                <Label htmlFor="fusion">{t("fusion.label")}</Label>
                <Select
                  value={getCurrentValue("fusion")}
                  onValueChange={(value) =>
                    setEditedConfig({
                      ...editedConfig,
                      fusion: value as ContextFusion,
                    })
                  }
                >
                  <SelectTrigger id="fusion">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="auto">{autoFusionLabel}</SelectItem>
                    <SelectItem value="rrf">{t("fusion.rrf")}</SelectItem>
                    <SelectItem value="weighted">
                      {t("fusion.weighted")}
                    </SelectItem>
                  </SelectContent>
                </Select>
                <p className="text-sm text-muted-foreground">
                  {t("fusion.description")}
                </p>
                <p className="text-sm text-muted-foreground">
                  {t("fusion.guidance")}
                </p>
                <p className="text-xs text-muted-foreground">
                  {t("fusion.autoDesc")}
                </p>
              </div>
            )}

            {/* #3014: shown only by a backend that reports the setting. */}
            {config?.user_facts_lane !== undefined && (
              <div className="space-y-3">
                <div className="flex items-center justify-between gap-4">
                  <div className="space-y-1">
                    <Label htmlFor="user_facts_lane">
                      {t("userFactsLane.label")}
                    </Label>
                    <p className="text-sm text-muted-foreground">
                      {t("userFactsLane.description")}
                    </p>
                    <p className="text-xs text-muted-foreground">
                      {t("userFactsLane.example")}
                    </p>
                    {/* #3076: the plan lacks the user-fact mark (gated
                        deployments only); informational, no call to action. */}
                    {config.user_fact_mark_state === "plan" && (
                      <p className="text-xs text-muted-foreground">
                        {t("userFactsLane.markNotInPlan")}
                      </p>
                    )}
                    {/* #3323: said before the switch is turned on, and only
                        where saving it on would send text: the check is
                        available and not switched off for this context. */}
                    {(config.user_fact_mark_state === "on" ||
                      config.user_fact_mark_state === "context_off") &&
                      getCurrentValue("user_facts_lane") !== true &&
                      getCurrentValue("user_fact_mark") !== "off" && (
                        <p className="text-xs text-muted-foreground">
                          {t("userFactsLane.markSendsText")}
                        </p>
                      )}
                    {/* null: the server could not tell (it failed to read the
                        plan); an older backend omits the field. */}
                    {config.user_fact_mark_state === null &&
                      getCurrentValue("user_facts_lane") !== true &&
                      getCurrentValue("user_fact_mark") !== "off" && (
                        <p className="text-xs text-muted-foreground">
                          {t("userFactsLane.markStateUnknown")}
                        </p>
                      )}
                    {storeTurnsEnabled && (
                      <p className="text-xs text-muted-foreground">
                        {tStoreTurns("laneLocked")}
                      </p>
                    )}
                  </div>
                  <Switch
                    id="user_facts_lane"
                    checked={getCurrentValue("user_facts_lane") === true}
                    onCheckedChange={(checked) =>
                      setEditedConfig({
                        ...editedConfig,
                        user_facts_lane: checked,
                        // #3095: turning the lane off drops a staged change of
                        // the user-fact mark checkbox; #3245: and of the caps.
                        ...(checked
                          ? {}
                          : {
                              user_fact_mark: undefined,
                              user_facts_lane_rows: undefined,
                              user_facts_lane_chars: undefined,
                              // #3245: a lane job staged on cannot take
                              // effect without the lane.
                              ...(editedConfig.sleep_lane_picker === true
                                ? { sleep_lane_picker: undefined }
                                : {}),
                              ...(editedConfig.sleep_lane_questions === true
                                ? { sleep_lane_questions: undefined }
                                : {}),
                            }),
                      })
                    }
                    disabled={saving || storeTurnsEnabled}
                  />
                </div>
                {/* #3095: the context's user-fact mark setting, offered only
                    where the mark is available and the server reports it.
                    #3100: and only while the lane is on in the form, since
                    nothing is judged or sent while it is off. */}
                {config.user_fact_mark !== undefined &&
                  (config.user_fact_mark_state === "on" ||
                    config.user_fact_mark_state === "context_off") &&
                  getCurrentValue("user_facts_lane") === true && (
                    <div className="flex items-start gap-3 pl-4">
                      <Checkbox
                        id="user_fact_mark"
                        className="mt-0.5"
                        checked={getCurrentValue("user_fact_mark") === "auto"}
                        onCheckedChange={(checked) =>
                          setEditedConfig({
                            ...editedConfig,
                            user_fact_mark: checked === true ? "auto" : "off",
                          })
                        }
                        disabled={saving || storeTurnsEnabled}
                      />
                      <div className="space-y-1">
                        <Label htmlFor="user_fact_mark">
                          {t("userFactsLane.markLabel")}
                        </Label>
                        <p className="text-sm text-muted-foreground">
                          {t("userFactsLane.markDescription")}
                        </p>
                      </div>
                    </div>
                  )}
                {/* #3245: the lane's caps, shown only by a backend that
                    reports them and only while the lane is on in the form. */}
                {getCurrentValue("user_facts_lane") === true && (
                  <>
                    {config.user_facts_lane_rows !== undefined &&
                      renderCapInput(
                        "user_facts_lane_rows",
                        t("userFactsLane.rowsLabel"),
                        t("userFactsLane.rowsHelp"),
                        t("userFactsLane.rowsPlaceholder"),
                        laneRowsInvalid,
                        t("userFactsLane.rowsInvalid"),
                      )}
                    {config.user_facts_lane_chars !== undefined &&
                      renderCapInput(
                        "user_facts_lane_chars",
                        t("userFactsLane.charsLabel"),
                        t("userFactsLane.charsHelp"),
                        t("userFactsLane.charsPlaceholder"),
                        laneCharsInvalid,
                        t("userFactsLane.charsInvalid"),
                      )}
                    {laneSettingsLocked &&
                      (config.user_facts_lane_rows !== undefined ||
                        config.user_facts_lane_chars !== undefined) && (
                        <p className="pl-4 text-sm text-muted-foreground">
                          {t("userFactsLane.capsOwnerOnly")}
                        </p>
                      )}
                  </>
                )}
              </div>
            )}

            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <Label htmlFor="fetch_factor">{t("fetchFactorLabel")}</Label>
                <Badge variant="outline">
                  {getCurrentValue("fetch_factor")}x
                </Badge>
              </div>
              <Input
                id="fetch_factor"
                type="number"
                min="1"
                max="10"
                value={getCurrentValue("fetch_factor")}
                onChange={(e) => {
                  const val = parseInt(e.target.value);
                  if (isNaN(val)) return;
                  setEditedConfig({
                    ...editedConfig,
                    fetch_factor: Math.max(1, Math.min(10, val)),
                  });
                }}
                className="font-mono"
              />
              <p className="text-sm text-muted-foreground">
                {t("fetchFactorDesc")}
                <br />
                {t("fetchFactorExample", {
                  count: getCurrentValue("fetch_factor") * 10,
                })}
              </p>
            </div>

            <div className="rounded-lg bg-blue-50 dark:bg-blue-950 p-4">
              <div className="flex items-start gap-2">
                <Info className="h-4 w-4 text-blue-600 dark:text-blue-400 mt-0.5" />
                <div className="space-y-1">
                  <p className="text-sm font-medium text-blue-900 dark:text-blue-100">
                    {t("impactOnQuality")}
                  </p>
                  <p className="text-xs text-blue-700 dark:text-blue-300">
                    {rerankingDisabledByDeployment
                      ? t("impactOnQualityDescNoRerank")
                      : t("impactOnQualityDesc")}
                  </p>
                </div>
              </div>
            </div>
          </CardContent>
        </Card>

        {/* Reranker Configuration — not rendered when the deployment does
            not rerank (#1580) */}
        {/* #3393: a key stored earlier can still be in use there */}
        {rerankingDisabledByDeployment && externalRerankerNotice}
        {!rerankingDisabledByDeployment && (
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Sparkles className="h-5 w-5" />
                {platformReranker === true
                  ? t("rerankerConfigPlatform")
                  : t("rerankerConfig")}
                {rerankerDirty && unsavedBadge}
              </CardTitle>
              <CardDescription>
                {shownRerankerDefaults
                  ? t("rerankerConfigDesc", {
                      provider: providerLabel(
                        shownRerankerDefaults.reranker_provider,
                      ),
                      model: shownRerankerDefaults.reranker_model,
                    })
                  : t("rerankerConfigDescPlain")}
              </CardDescription>
              {!rerankerKeysRefused && (
                <p className="text-sm text-muted-foreground">
                  {t("rerankerDataSent")}
                </p>
              )}
            </CardHeader>
            <CardContent className="space-y-6">
              {/* #1646: the tier without reranking gets the gate notice — the
                  tier the matrix names, and the upgrade CTA only where the
                  gate allows one (#1643). Pending renders nothing, and the
                  deployment refusal hides the whole card above (#1580). */}
              <FeatureGateNotice
                gate={rerank}
                className="mb-0"
                noun={
                  platformReranker === true
                    ? undefined
                    : t("rerankingOwnKeyNoun")
                }
              />

              {externalRerankerNotice}

              {/* #1167: only offer the configure-keys CTA when BYOK is on —
                  with BYOK off the external-keys page cannot add a key, so
                  show the headline without a dangling link. */}
              {rerank.state === "allowed" && !hasAnyRerankerAvailable && (
                <Alert>
                  <AlertCircle className="h-4 w-4" />
                  <AlertDescription>
                    <p className="font-medium mb-2">{t("noRerankerKeys")}</p>
                    {showConfigureKeysCta && (
                      <p className="text-sm">
                        {/* t.rich with a <link> tag in the message — splitting
                            on an English substring broke non-English locales. */}
                        {t.rich("configureRerankerKeys", {
                          link: (chunks) => (
                            <Link
                              href="/workspace/integrations/external-keys"
                              className="underline font-medium"
                            >
                              {chunks}
                            </Link>
                          ),
                        })}
                      </p>
                    )}
                  </AlertDescription>
                </Alert>
              )}

              <div
                className={cn(
                  "space-y-6",
                  rerankSwitchDisabled && "opacity-50 pointer-events-none",
                )}
              >
                <div className="flex items-center justify-between">
                  <div className="space-y-0.5">
                    <Label htmlFor="use_rerank" className="text-base">
                      {t("enableReranking")}
                    </Label>
                    <p className="text-sm text-muted-foreground">
                      {searchDefaults
                        ? t("enableRerankingDesc", {
                            state: searchDefaults.use_rerank
                              ? t("deploymentDefaultOn")
                              : t("deploymentDefaultOff"),
                          })
                        : t("enableRerankingDescPlain")}
                    </p>
                  </div>
                  <Switch
                    id="use_rerank"
                    checked={getCurrentValue("use_rerank")}
                    onCheckedChange={(checked) =>
                      setEditedConfig({ ...editedConfig, use_rerank: checked })
                    }
                    disabled={rerankSwitchDisabled}
                  />
                </div>

                {getCurrentValue("use_rerank") && (
                  <>
                    <div className="space-y-3">
                      <Label htmlFor="reranker_provider">{t("provider")}</Label>
                      <Select
                        value={getCurrentValue("reranker_provider")}
                        onValueChange={(value) =>
                          handleProviderChange(
                            value as "voyage" | "cohere" | "self_hosted",
                          )
                        }
                        // pointer-events-none above only stops the mouse; the
                        // Radix trigger stays keyboard-reachable unless disabled.
                        disabled={controlsDisabled}
                      >
                        <SelectTrigger id="reranker_provider">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem
                            value="self_hosted"
                            disabled={!selfHostedAvailable}
                          >
                            <span className="flex items-center gap-2">
                              {t("selfHostedLocal")}
                              <Badge
                                variant="outline"
                                className={cn(
                                  "ml-1 text-xs",
                                  selfHostedAvailable
                                    ? "border-green-500 text-green-700 dark:text-green-400"
                                    : "text-muted-foreground",
                                )}
                              >
                                {selfHostedAvailable
                                  ? t("selfHostedAvailable")
                                  : t("selfHostedUnavailable")}
                              </Badge>
                            </span>
                          </SelectItem>
                          {renderApiProviderItem(
                            "voyage",
                            "Voyage AI",
                            hasVoyageKey,
                          )}
                          {renderApiProviderItem(
                            "cohere",
                            "Cohere",
                            hasCohereKey,
                          )}
                        </SelectContent>
                      </Select>
                      <p className="text-sm text-muted-foreground">
                        {getProviderDescription()}
                      </p>
                      {selectedProviderUnavailable && (
                        <Alert>
                          <AlertCircle className="h-4 w-4" />
                          <AlertDescription>
                            {currentProvider === "self_hosted" ? (
                              <p className="text-sm">
                                {platformReranker === false &&
                                !rerankerKeysRefused
                                  ? t("noPlatformReranker")
                                  : t("selfHostedUnavailableDetail")}
                              </p>
                            ) : showConfigureKeysCta ? (
                              <p className="text-sm">
                                {t.rich("configureRerankerKeys", {
                                  link: (chunks) => (
                                    <Link
                                      href="/workspace/integrations/external-keys"
                                      className="underline font-medium"
                                    >
                                      {chunks}
                                    </Link>
                                  ),
                                })}
                              </p>
                            ) : (
                              // #1167: BYOK off — key setup is not available in
                              // this deployment, so no configure link. #1572:
                              // same when the keyless self_hosted default is up.
                              <p className="text-sm">{t("noRerankerKeys")}</p>
                            )}
                          </AlertDescription>
                        </Alert>
                      )}
                    </div>

                    <div className="space-y-3">
                      <Label htmlFor="reranker_model">{t("model")}</Label>
                      <Select
                        value={getCurrentValue("reranker_model")}
                        onValueChange={(value) =>
                          setEditedConfig({
                            ...editedConfig,
                            reranker_model: value,
                          })
                        }
                        disabled={controlsDisabled}
                      >
                        <SelectTrigger id="reranker_model">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {availableModels.map((model) => (
                            <SelectItem key={model.value} value={model.value}>
                              {model.label}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                      <p className="text-sm text-muted-foreground">
                        {currentProvider === "voyage"
                          ? t("voyageBestQuality")
                          : currentProvider === "self_hosted"
                            ? t("qwen3BestQuality")
                            : t("cohereBestQuality")}
                      </p>
                    </div>
                  </>
                )}
              </div>
            </CardContent>
          </Card>
        )}

        {/* Content chunk vectors (#2104) — only with a backend that
            reports them, including content_chunks_can_change (#2015, #2119) */}
        {chunksShown && (
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Layers className="h-5 w-5" />
                {t("contentChunks.title")}
                {storedChunks &&
                  (chunksInactive ? (
                    <Badge variant="outline" className="text-muted-foreground">
                      {t("contentChunks.inactiveBadge")}
                    </Badge>
                  ) : (
                    <Badge
                      variant="outline"
                      className="border-green-500 text-green-700 dark:text-green-400"
                    >
                      {t("contentChunks.activeBadge")}
                    </Badge>
                  ))}
              </CardTitle>
              <CardDescription>
                {t("contentChunks.description")}
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="flex items-center justify-between gap-4">
                <div className="space-y-0.5">
                  <Label htmlFor="content_chunks_enabled" className="text-base">
                    {t("contentChunks.toggleLabel")}
                  </Label>
                  <p
                    id="content-chunks-desc"
                    className="text-sm text-muted-foreground"
                  >
                    {t("contentChunks.toggleDesc")}
                  </p>
                </div>
                <Switch
                  id="content_chunks_enabled"
                  checked={currentChunks}
                  onCheckedChange={handleChunksToggle}
                  // Not while a save is in flight (#2159: the toggle body
                  // carries the stored values of the staged fields).
                  disabled={chunksSwitchBlocked || saving || toggleSaving}
                  aria-describedby={
                    chunksBlockedReason
                      ? "content-chunks-desc content-chunks-reason"
                      : "content-chunks-desc"
                  }
                />
              </div>

              {chunksBlockedReason && (
                <p
                  id="content-chunks-reason"
                  className="text-sm text-muted-foreground"
                >
                  {chunkReasonText(chunksBlockedReason)}
                </p>
              )}

              {chunksInactiveForPlan && (
                <Alert>
                  <Info className="h-4 w-4" />
                  <AlertDescription className="space-y-1">
                    <p className="text-sm">
                      {chunksReason === "cap"
                        ? t("contentChunks.inactiveCap", {
                            inUse: chunksInUse,
                            limit: chunksLimit,
                          })
                        : t("contentChunks.inactivePlan")}
                    </p>
                    <p className="text-sm">{t("contentChunks.inactiveKept")}</p>
                  </AlertDescription>
                </Alert>
              )}

              {chunksBackfillPending > 0 && (
                <div className="flex items-center gap-2 text-sm text-muted-foreground">
                  {/* A snapshot, not live progress: no spinner. */}
                  <Info className="h-4 w-4 shrink-0" />
                  <span>
                    {t("contentChunks.backfillPending", {
                      count: chunksBackfillPending,
                    })}
                  </span>
                </div>
              )}
            </CardContent>
          </Card>
        )}

        {/* Embedding Configuration (Read-only) */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Database className="h-5 w-5" />
              {t("embeddingConfig")}
            </CardTitle>
            <CardDescription>{t("embeddingConfigDesc")}</CardDescription>
          </CardHeader>
          <CardContent>
            <Alert>
              <Info className="h-4 w-4" />
              <AlertDescription>{t("embeddingImmutable")}</AlertDescription>
            </Alert>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mt-4">
              <div className="p-4 bg-gray-50 dark:bg-gray-900 rounded-lg">
                <p className="text-sm text-muted-foreground mb-1">
                  {t("embeddingModel")}
                </p>
                <p className="font-mono font-semibold">
                  {config.embedding_model || "text-embedding-3-small"}
                </p>
              </div>
              <div className="p-4 bg-gray-50 dark:bg-gray-900 rounded-lg">
                <p className="text-sm text-muted-foreground mb-1">
                  {t("vectorDimensions")}
                </p>
                <p className="font-mono font-semibold">
                  {config.embedding_dimensions || 512}
                </p>
              </div>
            </div>
          </CardContent>
        </Card>

        {/* #3245: the experimental Sleep jobs, the last card, so the save
            bar below stays last in the focus order. */}
        {sleepJobsShown && (
          <SleepJobsSection
            contextId={contextId}
            config={config}
            values={{
              sleep_lane_picker: getCurrentValue("sleep_lane_picker"),
              sleep_lane_questions: getCurrentValue("sleep_lane_questions"),
              sleep_topic_bundles: getCurrentValue("sleep_topic_bundles"),
            }}
            laneOn={getCurrentValue("user_facts_lane") === true}
            dirty={{
              sleep_lane_picker: pickerDirty,
              sleep_lane_questions: questionsDirty,
              sleep_topic_bundles: bundlesDirty,
            }}
            saving={saving}
            onChange={(patch: SleepJobEdits) =>
              setEditedConfig({ ...editedConfig, ...patch })
            }
            deploymentOff={deploymentSaysJobsOff}
            locked={laneSettingsLocked}
            onStateStale={rereadConfig}
          />
        )}

        {/* Save bar for the staged fields (#2159): in the flow after the
            last card (so it is also last in the focus order), sticking to
            the bottom of the viewport while the section is scrolled — not a
            fixed overlay. Shown only while something is unsaved; its live
            region stays mounted. The same bar as the context settings above
            it (#2595). */}
        <UnsavedChangesBar
          open={isDirty}
          data-testid="search-settings-save-bar"
          message={
            capsInvalid
              ? t("userFactsLane.capsInvalid")
              : cannotSave
              ? t("providerUnavailableCannotSave")
              : t("unsavedFields", {
                  fields: format.list(dirtyNames, {
                    style: "short",
                    type: "unit",
                  }),
                })
          }
          discardLabel={t("discardChanges")}
          saveLabel={t("saveChanges")}
          savingLabel={t("saving")}
          onDiscard={refreshConfig}
          onSave={handleSave}
          saving={saving}
          discardDisabled={saving || toggleSaving}
          saveDisabled={
            saving || toggleSaving || !!cannotSave || capsInvalid
          }
        />
      </div>

      {/* #2104: confirm a content chunk change; confirming saves it (#2159) */}
      <AlertDialog open={chunkDialogOpen} onOpenChange={setChunkDialogOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {chunkTarget
                ? t("contentChunks.enableConfirmTitle")
                : t("contentChunks.disableConfirmTitle")}
            </AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2">
                {chunkTarget ? (
                  <>
                    <p>
                      {config.embedding_provider
                        ? t("contentChunks.enableConfirmBody", {
                            provider: config.embedding_provider,
                          })
                        : t("contentChunks.enableConfirmBodyNoProvider")}
                    </p>
                    {/* Only where the reranker is actually called: the
                        plan and the deployment both allow it (#1645). */}
                    {useRerank && rerank.state === "allowed" && (
                      <p>{t("contentChunks.enableConfirmRerank")}</p>
                    )}
                    <p>{t("contentChunks.enableConfirmBackfill")}</p>
                  </>
                ) : (
                  <p>{t("contentChunks.disableConfirmBody")}</p>
                )}
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tCommon("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={confirmChunksToggle}>
              {chunkTarget
                ? t("contentChunks.confirmEnable")
                : t("contentChunks.confirmDisable")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
