"use client";

/**
 * First-run onboarding flow (Issue #952).
 *
 * Guides a brand-new user to a "value moment" in ~5 minutes: create a first
 * context, save a sample memory, and recall it — all in-app — then points them
 * at MCP for ongoing memory creation (the real workflow; the web app is a
 * management UI, memories are normally written by AI clients via MCP tools).
 *
 * Design decisions (gate1 green, PM-reviewed — see issue #952):
 *  - Trigger: workspace owner with no contexts, or a verified practice checkpoint
 *    (localStorage). No server-side "seen" flag — re-showing on a fresh device
 *    or after deleting all contexts is acceptable for 1.0.
 *  - Hybrid value moment: a minimal in-app remember()/recall() makes the first
 *    recall return a recognizable hit, WITHOUT pulling in the #951 importer.
 *  - recall-vs-explore explainer is COPY ONLY: recall does NOT auto-trigger
 *    explore (mixing graph signals into recall degrades precision, #120/#216).
 *  - Dismissible modal on the dashboard, outside the authentication flow.
 *  - The `?context=<id>` navigation (URL-driven current context, #246) is
 *    deferred to the final "Finish" CTA: navigating mid-flow would remount this
 *    card and (with 1 context now) hide it, killing the stepper.
 *  - remember/recall need available embeddings; if absent we show a
 *    non-error "set up embeddings" notice instead of a guaranteed-to-fail flow.
 *  - First screens (#2701), once per user: language and timezone before the
 *    practice, then connecting an AI chat client over MCP (IntroSteps) right
 *    after the first context is created, since that is where the AI saves.
 *    Saving and recalling in the web app after that is optional. A replay
 *    skips them; a workspace without an embedding key gets the key notice
 *    first.
 *  - MCP links (#2698) point at the connection card on the Integrations
 *    entry: clients register over OAuth, so a new user needs no API key.
 *  - #3247: creating the context always ends on the connection screen (the
 *    per-client steps), a replay from Getting started and a second workspace
 *    included; "do this later" moves on, and the same steps stay on the
 *    Integrations connection card. #3256: the screen shows no `?context=`
 *    URL, only the deployment's plain MCP URL where a client's steps need it.
 *  - #3264: while the guide is open or still deciding whether to open, it
 *    holds the one-time announcement-email question closed, so the two modal
 *    dialogs never stack; the question opens after the guide closes.
 *  - #3326: the context step asks what the context is for (lib/contextUses).
 *    The choice, the name a pending create sent and settings not applied yet
 *    are in the stored progress: a reload finds the created context by its
 *    name and applies what is missing. Skipping creates the context as before.
 */

import Link from "next/link";
import { useState, useEffect, useCallback, useRef } from "react";
import { useAuth } from "@/contexts/AuthContext";
import { advancePractice, claimPractice, endPracticeProgress, leaveConnectProgress, onboardingScope, practiceContextName, readIntro, readProgress, saveChoice, settingsApplied, updateProgress, writeIntro, type IntroStage, type PracticeProgress } from "./progress";
import { ChatStep, MCP_CONNECTION_HREF, PreferencesStep } from "./IntroSteps";
import { KaguraLogo } from "@/components/icons/KaguraLogo";
import { useHoldAnnouncementPrompt } from "@/components/account/announcementPromptHold";
import { ApiError } from "@/lib/api/base";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import {
  ArrowRight,
  Check,
  Search,
  KeyRound,
  ExternalLink,
} from "lucide-react";

import { useWorkspace } from "@/contexts/WorkspaceContext";
import { getContexts, createContext } from "@/lib/api/contexts";
import { rememberMemory, recallMemories } from "@/lib/api/memory";
import { checkOpenAIKeyStatus } from "@/lib/api/workspaces";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useFeatureGate } from "@/hooks/useFeatureGate";
import { useErrorGate } from "@/hooks/useErrorGate";
import { applyContextSetup, CONTEXT_USE_PRESETS, type ContextUse } from "@/lib/contextUses";
import { ContextUseChoice, contextUseAllowed, useContextUseText } from "@/components/contexts/ContextUseChoice";
import { FeatureGateNotice } from "@/components/common/FeatureGateNotice";
import type { Context } from "@/lib/types/context";
import type { RecallResultItem } from "@/lib/types/memory";

import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { InlineSpinner } from "@/components/common/LoadingState";

type Step = "context" | "memory" | "recall" | "done" | "recovery" | "stopped";

interface PracticeOptions {
  replay?: boolean;
  onClose?: () => void;
  onCreated?: (context: Context) => void;
}

export function OnboardingCard({ replay = false, onClose, onCreated }: PracticeOptions) {
  const { user } = useAuth();
  const { currentWorkspace, loading } = useWorkspace();
  // #3264: undecided until the workspace is known.
  useHoldAnnouncementPrompt(!!user?.id && (loading || !currentWorkspace));
  // Only owners can create a private practice context. Others use the read-only guide.
  if (!user?.id || loading || !currentWorkspace || currentWorkspace.current_user_role !== "owner") return null;
  const scope = onboardingScope(user.id, currentWorkspace.id);
  return <PracticeCard key={scope} scope={scope} userId={user.id} replay={replay} onClose={onClose} onCreated={onCreated} />;
}

function PracticeCard({ scope, userId, replay, onClose, onCreated }: PracticeOptions & { scope: string; userId: string }) {
  const t = useTranslations("onboarding");
  const tContexts = useTranslations("contexts");
  const useText = useContextUseText();
  const router = useRouter();
  const {
    currentWorkspace,
    currentWorkspaceId,
    loading: workspaceLoading,
  } = useWorkspace();

  // `ready` gates the first paint: we render nothing until the mount-time
  // checks (dismissed? role? zero contexts? has key?) resolve, to avoid a
  // flash of onboarding for users who shouldn't see it.
  const [ready, setReady] = useState(false);
  const [visible, setVisible] = useState(false);
  const [hasKey, setHasKey] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [probing, setProbing] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  // #3264: no announcement-email question over (or before) this guide.
  useHoldAnnouncementPrompt(!ready || visible);

  const [step, setStep] = useState<Step>("context");
  const [contextId, setContextId] = useState<string | null>(null);
  // #2701: language and timezone first, then the chat screen once the first
  // context exists (the AI saves into it); once per user. A replay from
  // Getting started goes straight to the practice.
  const [intro, setIntro] = useState<IntroStage>(() => (replay ? "done" : readIntro(userId)));
  const advanceIntro = (next: IntroStage) => {
    writeIntro(userId, next);
    setIntro(next);
  };
  // #3247: the context this dialog just created; its connection screen comes
  // next even when the chat screen was already seen (intro "done").
  const [connectContextId, setConnectContextId] = useState<string | null>(null);
  // #3326: what the first context is for. A reload starts from the stored choice.
  const [use, setUse] = useState<ContextUse | null>(() => readProgress(scope).use ?? null);
  const [aboutYou, setAboutYou] = useState(() => !readProgress(scope).aboutYouOff);
  const [notApplied, setNotApplied] = useState(false);
  const [createRefusal, setCreateRefusal] = useState<unknown>(null);
  const createGate = useErrorGate(createRefusal, "contexts");
  const shared = useFeatureGate("shared_contexts");
  const invite = useFeatureGate("team_invitations");
  const choose = (next: ContextUse | null, nextAboutYou: boolean) => {
    setUse(next);
    setAboutYou(nextAboutYou);
    void saveChoice(scope, next ?? undefined, !nextAboutYou);
  };
  // Next and "do this later" leave the screen for good. The stored stage
  // decides, not `intro`, which a replay forces to "done": a stored "chat" is
  // this screen and is done now, while a stored "prefs" stays (a replay never
  // showed the language screen).
  const leaveConnect = () => {
    setConnectContextId(null);
    void leaveConnectProgress(scope);
    if (readIntro(userId) === "chat") advanceIntro("done");
  };
  // The sample copy follows the UI language until the user edits it (the
  // language can change on the first screen, #2701): state holds only the
  // edit, and the shown value falls back to the current translation. Never
  // re-seed it from an effect keyed on `t`, which would clobber the edits.
  const [summaryEdit, setSummary] = useState<string | null>(null);
  const [contentEdit, setContent] = useState<string | null>(null);
  const [queryEdit, setQuery] = useState<string | null>(null);
  const summary = summaryEdit ?? t("memory.sampleSummary");
  const content = contentEdit ?? t("memory.sampleContent");
  const query = queryEdit ?? t("recall.sampleQuery");
  const [results, setResults] = useState<RecallResultItem[]>([]);
  const [busy, setBusy] = useState(false);
  // A pending create or save keeps the guide open (a second write must not
  // start from a closed and replayed guide); a read-only Recall does not.
  // #3326: settings applied after a reload can overlap a save, so they count apart.
  const [writeRunning, setWritePending] = useState(false);
  const [applying, setApplying] = useState(false);
  const writePending = writeRunning || applying;
  const [actionError, setActionError] = useState<string | null>(null);
  const writing = useRef(false);

  // Issue #1167: with BYOK off the key-status probe 404s and env keys serve
  // embeddings — skip the probe (hasKey keeps its default true → normal
  // onboarding, no "configure key" CTA pointing at a disabled page).
  const systemFeatures = useSystemFeatures();
  const byokEnabled = systemFeatures?.byok === true;

  // Getting started passes an inline onClose; reading it through a ref keeps a
  // parent re-render from re-running the probe below in the middle of a write.
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  });

  // #3326: a failure keeps the context; the stored mark makes a reload try again.
  const applyUse = useCallback(async (id: string, on: boolean, repeat: boolean) => {
    setApplying(true);
    try {
      await applyContextSetup(id, { aboutYou: on }, { onlyIfUntouched: repeat });
      await settingsApplied(scope, id);
      setNotApplied(false);
    } catch {
      setNotApplied(true);
    } finally {
      setApplying(false);
    }
  }, [scope]);

  useEffect(() => {
    let alive = true;
    // Wait for the workspace to hydrate — current_user_role is null mid-load.
    // Also wait for the feature flags (#1167) so the byok gate below reads a
    // resolved value instead of skipping the probe on the loading state.
    if (workspaceLoading || !currentWorkspace || !currentWorkspaceId) return;
    if (systemFeatures === null) return;

    let saved = readProgress(scope);
    if (saved.step === "ended" || (saved.dismissed && !replay)) {
      setReady(true);
      return;
    }
    (async () => {
      setProbing(true);
      try {
        const { contexts } = await getContexts();
        if (!alive) return;
        setLoadFailed(false);
        // The server lists only this user's accessible contexts in the selected workspace.
        const own = (ctx: Context) => ctx.is_private === (saved.use !== "team") && !ctx.is_public && ctx.workspace_id === currentWorkspaceId && ctx.created_by === userId;
        // #3326: a reload during the create. The name is unique to it, so a
        // match is the context that was created: go on with it.
        const made = saved.step === "creating" && saved.name ? contexts.find(ctx => ctx.name === saved.name && own(ctx)) : undefined;
        if (made && await advancePractice(scope, { step: "creating" }, { step: "memory", contextId: made.id, connect: true })) saved = readProgress(scope);
        if (!alive) return;
        const sample = contexts.find(ctx => ctx.id === saved.contextId && own(ctx));
        if (saved.step === "creating" || saved.step === "saving" || (saved.contextId && !sample)) {
          setStep("recovery");
          setVisible(true);
          return;
        }
        if (contexts.length > 0 && !sample) {
          setVisible(false);
          onCloseRef.current?.();
          return;
        }
        if (sample) {
          setContextId(sample.id);
          // #3247: a reload before the connection screen was left shows it again.
          if (saved.connect) setConnectContextId(sample.id);
          setStep(saved.step === "recall" ? "recall" : "memory");
          if (saved.apply) void applyUse(sample.id, !saved.aboutYouOff, true);
        }
        const status = byokEnabled ? await checkOpenAIKeyStatus(currentWorkspaceId).catch(() => null) : null;
        if (!alive) return;
        if (status) setHasKey(status.embedding_available !== false);
        setVisible(true);
      } catch {
        // Only a launch from Getting started shows the retry (#2710). On the
        // dashboard a failed probe keeps the card hidden rather than opening
        // an error over the user's real dashboard.
        if (alive && replay) {
          setLoadFailed(true);
          setVisible(true);
        }
      } finally {
        if (alive) { setReady(true); setProbing(false); }
      }
    })();

    return () => {
      alive = false;
    };
    // byokEnabled is derived from systemFeatures, so listing systemFeatures
    // alone covers both.
  }, [workspaceLoading, currentWorkspace, currentWorkspaceId, systemFeatures, scope, userId, replay, byokEnabled, loadAttempt, applyUse]);

  const dismiss = useCallback(() => {
    void updateProgress(scope, current => ({ ...current, dismissed: true }));
    setVisible(false);
    onClose?.();
  }, [scope, onClose]);

  const endPractice = async () => {
    await endPracticeProgress(scope);
    setVisible(false);
    if (onClose) onClose();
    else router.push("/workspace/contexts");
  };

  const handleCreateContext = async (chosen: ContextUse | null) => {
    if (!currentWorkspaceId || writing.current) return;
    writing.current = true;
    setBusy(true);
    setWritePending(true);
    setActionError(null);
    setCreateRefusal(null);
    setUse(chosen);
    const isPrivate = chosen ? CONTEXT_USE_PRESETS[chosen].is_private : true;
    const applies = !!chosen && CONTEXT_USE_PRESETS[chosen].offers_about_you;
    const name = practiceContextName();
    // Explicit undefined: a skipped choice must not leave an earlier one stored.
    const choice: Partial<PracticeProgress> = {
      use: chosen ?? undefined,
      aboutYouOff: applies && !aboutYou ? true : undefined,
      apply: applies ? true : undefined,
    };
    const claimed: PracticeProgress = { step: "creating", name, ...choice };
    try {
      if (!await claimPractice(scope, "context", claimed)) { setStep("recovery"); return; }
      const ctx = await createContext({
        name,
        display_name: "My First Context",
        is_private: isPrivate,
        ...(chosen ? { usage_guide: useText.guide(chosen) } : {}),
        expected_workspace_id: currentWorkspaceId,
      });
      if (ctx.workspace_id !== currentWorkspaceId || ctx.is_private !== isPrivate || ctx.is_public || ctx.created_by !== userId) {
        setStep("recovery"); return;
      }
      if (!await advancePractice(scope, claimed, { step: "memory", contextId: ctx.id, connect: true })
        // Another tab may have found the context by its name and moved on with it.
        && readProgress(scope).contextId !== ctx.id) { setStep("recovery"); return; }
      onCreated?.(ctx);
      setContextId(ctx.id);
      setConnectContextId(ctx.id);
      // Before the settings: the person may leave the connection screen first.
      setStep("memory");
      if (applies) await applyUse(ctx.id, aboutYou, false);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        await endPracticeProgress(scope);
        setStep("stopped");
        setActionError(t(error.details?.reason === "workspace_changed" ? "errors.workspaceChanged" : "errors.conflict"));
      } else {
        if (error instanceof ApiError && error.status >= 400 && error.status < 500) await advancePractice(scope, claimed, { step: "context", apply: undefined });
        else setStep("recovery");
        setCreateRefusal(error);
        setActionError(t("errors.createFailed"));
      }
    } finally {
      writing.current = false;
      setWritePending(false);
      setBusy(false);
    }
  };

  // #3022: the workspace memory limit gets its own text, not the generic
  // "couldn't save": the administrator where the server names one (no billing),
  // else the upgrade where a higher plan holds more (`required_plan`).
  const memoryLimitMessage = (error: unknown): string | null => {
    if (!(error instanceof ApiError) || error.gate?.state !== "quota" || error.gate.quotaType !== "memories") return null;
    const { current, limit } = error.gate;
    const base = current !== undefined && limit !== undefined ? t("errors.memoryLimit", { current, limit }) : t("errors.memoryLimitNoCounts");
    const remedies = Array.isArray(error.details?.remedies) ? (error.details.remedies as unknown[]) : [];
    if (remedies.includes("admin")) return `${base} ${t("errors.memoryLimitAdmin")}`;
    if (typeof error.details?.required_plan === "string") return `${base} ${t("errors.memoryLimitUpgrade")}`;
    return base;
  };

  const handleSaveMemory = async () => {
    if (!contextId || !currentWorkspaceId || writing.current) return;
    writing.current = true;
    setBusy(true);
    setWritePending(true);
    setActionError(null);
    const claimed = { step: "saving", contextId } as const;
    try {
      if (!await claimPractice(scope, "memory", claimed)) { setStep("recovery"); return; }
      await rememberMemory({
        // The server takes this only for a private context (#3326: a team
        // context is shared by choice).
        ...(use === "team" ? {} : { private_workspace_id: currentWorkspaceId }),
        summary: summary.trim(),
        content: content.trim(),
        type: "note",
        importance: 0.7,
        context: { context_id: contextId },
      });
      if (!await advancePractice(scope, claimed, { step: "recall", contextId })) { setStep("recovery"); return; }
      setStep("recall");
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        await endPracticeProgress(scope, contextId);
        setStep("stopped");
        setActionError(t(error.details?.reason === "workspace_changed" ? "errors.workspaceChanged" : "errors.conflict"));
      } else {
        if (error instanceof ApiError && error.status >= 400 && error.status < 500) await advancePractice(scope, claimed, { step: "memory", contextId });
        else setStep("recovery");
        setActionError(memoryLimitMessage(error) ?? t("errors.saveFailed"));
      }
    } finally {
      writing.current = false;
      setWritePending(false);
      setBusy(false);
    }
  };

  const handleRecall = async () => {
    if (!contextId) return;
    setBusy(true);
    setActionError(null);
    try {
      const res = await recallMemories({
        query: query.trim(),
        k: 3,
        filters: { context_id: contextId },
      });
      setResults(res.results);
      await endPracticeProgress(scope, contextId);
      setStep("done");
    } catch {
      setActionError(t("errors.recallFailed"));
    } finally {
      setBusy(false);
    }
  };

  const finish = () => {
    // Honor #246 URL-driven current context: land the user in the context they
    // just built. Deferred to here so mid-flow navigation can't remount/hide
    // the card.
    dismiss();
    if (contextId) {
      router.push(`/workspace/contexts?context=${contextId}`);
    }
  };

  if (!ready || !visible) return null;

  const stepIndex = step === "context" ? 1 : step === "memory" ? 2 : 3;
  // A resumed first visit (intro "chat") shows it for the practice context.
  const connectId = connectContextId ?? (intro === "chat" && step !== "context" ? contextId : null);

  // #3326: the stored step says what was interrupted. Only a create leaves the
  // context and its choice in doubt; `apply` says the settings are still due.
  const pending = step === "recovery" ? readProgress(scope) : null;
  const doubtfulUse = pending?.step === "creating" ? pending.use : undefined;
  const settingsDue = !notApplied && !!pending?.apply && (pending.step === "creating" || pending.step === "saving");

  return (
    <Dialog open={visible} onOpenChange={open => {
      if (open || writePending) return;
      // A load error is not a decision to skip onboarding: close without saving.
      if (loadFailed) { setVisible(false); onClose?.(); } else dismiss();
    }}>
      {/* Keep the panel opaque while it slides in so text stays legible over the backdrop. */}
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-xl data-[state=open]:!fade-in-100"
        onEscapeKeyDown={event => { if (writePending) event.preventDefault(); }}
        onInteractOutside={event => { if (writePending) event.preventDefault(); }}>
        <DialogHeader className="pr-6">
          <DialogTitle className="flex items-center gap-2">
            <span aria-hidden="true" className="shrink-0">
              <KaguraLogo variant="mark" className="h-6 w-6" />
            </span>
            {t("title")}
          </DialogTitle>
          <DialogDescription className="text-slate-600 dark:text-slate-300">{t("subtitle")}</DialogDescription>
        </DialogHeader>
        <div>
          {actionError && (createGate
            ? <FeatureGateNotice gate={createGate} />
            : <Alert variant="destructive" className="mb-4"><AlertDescription>{actionError}</AlertDescription></Alert>)}
          {notApplied && <Alert variant="destructive" className="mb-4"><AlertDescription>{tContexts("use.created")} {tContexts("use.aboutYouNotApplied")}</AlertDescription></Alert>}
        {loadFailed ? (
          <Alert variant="destructive"><AlertDescription>
            <p>{t("errors.loadFailed")}</p>
            <Button variant="outline" disabled={probing} onClick={() => setLoadAttempt(attempt => attempt + 1)}>
              {probing && <InlineSpinner />}{t("retryLoad")}
            </Button>
          </AlertDescription></Alert>
        ) : step === "stopped" ? (
          <Button variant="outline" onClick={endPractice}>{t("endPractice")}</Button>
        ) : step === "recovery" ? (
          <Alert><AlertDescription>
            <p>{t("recovery")}</p>
            {doubtfulUse && <p>{t("recoveryUse", { use: useText.label(doubtfulUse) })}</p>}
            {settingsDue && <p>{tContexts("use.aboutYouNotApplied")}</p>}
            <Button variant="link" onClick={() => { dismiss(); router.push("/workspace/contexts"); }}>{t("openContexts")}</Button>
            <Button variant="ghost" onClick={endPractice}>{t("endPractice")}</Button>
          </AlertDescription></Alert>
        ) : intro === "prefs" ? (
          <PreferencesStep onDone={() => advanceIntro("chat")} onBusyChange={setWritePending} />
        ) : !hasKey ? (
          // Informational gating notice (not an error): remember/recall need a
          // workspace embedding key. Point at the existing key-setup surface.
          <Alert>
            <KeyRound className="h-4 w-4" />
            <AlertTitle>{t("needsKey.title")}</AlertTitle>
            <AlertDescription className="space-y-3">
              <p>{t("needsKey.body")}</p>
              {/* Navigate to the known frontend route, NOT the backend's
                  external_keys_url — that value is "/integrations/external-keys"
                  (missing the /workspace route-group prefix) and 404s. */}
              <Button
                variant="outline"
                onClick={() =>
                  router.push("/workspace/integrations/external-keys")
                }
              >
                <KeyRound className="mr-2 h-4 w-4" />
                {t("needsKey.button")}
              </Button>
            </AlertDescription>
          </Alert>
        ) : connectId ? (
          // Once the first context exists, which is where the AI saves, and
          // after the key notice: MCP writes need the same embedding key.
          // The link to the Integrations card leaves nothing done, so this
          // screen comes back on the next visit.
          <ChatStep onNext={leaveConnect} onLater={leaveConnect} />
        ) : (
          <div className="space-y-4">
            {step !== "done" && (
              <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                {t("stepOf", { current: stepIndex, total: 3 })}
              </p>
            )}

            {step === "context" && (
              <div className="space-y-3">
                <div>
                  <h3 className="font-semibold">{t("context.title")}</h3>
                  <p className="text-sm text-muted-foreground">{t("context.lead")}</p>
                </div>
                <ContextUseChoice
                  question={tContexts("use.firstQuestion")}
                  value={use}
                  onChange={next => choose(next, true)}
                  aboutYou={aboutYou}
                  onAboutYouChange={on => choose(use, on)}
                  mayCreatePrivate
                  shared={shared}
                  showGuide
                  disabled={busy}
                />
                <div className="flex flex-wrap gap-2">
                  <Button
                    onClick={() => handleCreateContext(use)}
                    disabled={busy || !use || !contextUseAllowed(use, true, shared)}
                  >
                    {busy && <InlineSpinner />}
                    {t("context.createButton")}
                    <ArrowRight className="ml-2 h-4 w-4" />
                  </Button>
                  <Button variant="outline" onClick={() => handleCreateContext(null)} disabled={busy}>
                    {tContexts("use.skip")}
                  </Button>
                </div>
              </div>
            )}

            {step === "memory" && (
              <div className="space-y-3">
                <div>
                  <h3 className="font-semibold">{t("memory.title")}</h3>
                  <p className="text-sm text-muted-foreground">{t("memory.optional")}</p>
                  <p className="text-sm text-muted-foreground">
                    {t("memory.body")}
                  </p>
                  {use === "team" && <p className="text-sm font-medium">{t("memory.shared")}</p>}
                </div>
                <div className="space-y-2">
                  <Label htmlFor="onboarding-summary">
                    {t("memory.summaryLabel")}
                  </Label>
                  <Input
                    id="onboarding-summary"
                    value={summary}
                    onChange={(e) => setSummary(e.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="onboarding-content">
                    {t("memory.contentLabel")}
                  </Label>
                  <Textarea
                    id="onboarding-content"
                    rows={3}
                    value={content}
                    onChange={(e) => setContent(e.target.value)}
                  />
                </div>
                <Button
                  onClick={handleSaveMemory}
                  disabled={
                    busy || summary.trim().length < 10 || !content.trim()
                  }
                >
                  {busy && <InlineSpinner />}
                  {t("memory.saveButton")}
                  <ArrowRight className="ml-2 h-4 w-4" />
                </Button>
              </div>
            )}

            {step === "recall" && (
              <div className="space-y-3">
                <div>
                  <h3 className="font-semibold">{t("recall.title")}</h3>
                  <p className="text-sm text-muted-foreground">
                    {t("recall.body")}
                  </p>
                </div>
                <div className="space-y-2">
                  <Label htmlFor="onboarding-query">
                    {t("recall.queryLabel")}
                  </Label>
                  <Input
                    id="onboarding-query"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                  />
                </div>
                <Button onClick={handleRecall} disabled={busy || !query.trim()}>
                  {busy && <InlineSpinner />}
                  <Search className="mr-2 h-4 w-4" />
                  {t("recall.searchButton")}
                </Button>
              </div>
            )}

            {step === "done" && (
              <div className="space-y-4">
                <Alert>
                  <Check className="h-4 w-4" />
                  <AlertTitle>{t("done.title")}</AlertTitle>
                  <AlertDescription>{t("done.body")}</AlertDescription>
                </Alert>

                {results.length > 0 ? (
                  <div className="space-y-2">
                    <p className="text-sm font-medium">
                      {t("recall.resultsHeading")}
                    </p>
                    <ul className="space-y-2">
                      {results.map((r) => (
                        <li
                          key={r.memory_id}
                          className="rounded-md border bg-muted/30 p-3 text-sm"
                        >
                          <span>{r.summary}</span>
                          {typeof r.score === "number" && (
                            <span className="ml-2 text-xs text-muted-foreground">
                              {t("recall.scoreLabel", {
                                score: Math.round(r.score * 100),
                              })}
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : (
                  // Recall can legitimately return nothing (edited query,
                  // indexing lag right after remember) — don't leave the
                  // "value moment" screen blank.
                  <p className="text-sm text-muted-foreground">
                    {t("recall.noResults")}
                  </p>
                )}

                <div className="rounded-md border p-3">
                  <h4 className="mb-1 text-sm font-semibold">
                    {t("explainer.heading")}
                  </h4>
                  <p className="text-sm">
                    <span className="font-medium">
                      {t("explainer.recallTitle")}
                    </span>{" "}
                    — {t("explainer.recallBody")}
                  </p>
                  <p className="mt-1 text-sm">
                    <span className="font-medium">
                      {t("explainer.exploreTitle")}
                    </span>{" "}
                    — {t("explainer.exploreBody")}
                  </p>
                </div>

                <div className="rounded-md border border-dashed p-3">
                  <h4 className="mb-1 text-sm font-semibold">
                    {t("mcp.heading")}
                  </h4>
                  <p className="text-sm text-muted-foreground">
                    {t("mcp.body")}
                  </p>
                  <Button asChild variant="link" className="h-auto p-0">
                    <Link href={MCP_CONNECTION_HREF}>
                      {t("mcp.link")}
                      <ExternalLink className="ml-1 h-3 w-3" />
                    </Link>
                  </Button>
                </div>

                {use === "team" && invite.state === "allowed" && (
                  <div className="rounded-md border border-dashed p-3">
                    <h4 className="mb-1 text-sm font-semibold">{t("invite.heading")}</h4>
                    <p className="text-sm text-muted-foreground">{t("invite.body")}</p>
                    <Button asChild variant="link" className="h-auto p-0">
                      <Link href="/workspace/members">{t("invite.link")}</Link>
                    </Button>
                  </div>
                )}

                <Button onClick={finish}>{t("finish")}</Button>
              </div>
            )}
          </div>
        )}
        </div>
        <Button variant="ghost" disabled={writePending} onClick={dismiss} className="justify-self-end">
          {t("dismiss")}
        </Button>
      </DialogContent>
    </Dialog>
  );
}

export default OnboardingCard;
