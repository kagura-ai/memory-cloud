"use client";

import { useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { FolderOpen, SearchX } from "lucide-react";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { ContextualHelp } from "@/components/common/ContextualHelp";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { InlineSpinner } from "@/components/common/LoadingState";
import { recallMemories } from "@/lib/api/memory";
import type { Context } from "@/lib/types/context";
import type { RecallResultItem } from "@/lib/types/memory";
import { OnboardingCard } from "./OnboardingCard";
import { readProgress } from "./progress";

type AccessibleContext = Pick<Context, "id" | "name" | "display_name"> & Partial<Pick<Context, "memory_count">>;

/**
 * #3139: the guide starts collapsed once any context holds memories, unless the
 * practice wizard is mid-way (memory/saving/recall). An explicit choice wins.
 */
export function guideStartsOpen(stored: string | null, contexts: AccessibleContext[], wizardStep: string): boolean {
  if (stored === "open") return true;
  if (stored === "closed") return false;
  if (["memory", "saving", "recall"].includes(wizardStep)) return true;
  return !contexts.some(ctx => (ctx.memory_count ?? 0) > 0);
}

function GuideSearch({ contextId }: { contextId: string }) {
  const t = useTranslations("gettingStarted");
  const queryId = useId();
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<RecallResultItem[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const generation = useRef(0);
  return <>
    <Button asChild variant="link" className="h-auto p-0"><Link href={`/workspace/contexts/${encodeURIComponent(contextId)}`}>{t("openContext")}</Link></Button>
    <form className="mt-3 space-y-2" onSubmit={async event => {
      event.preventDefault();
      if (!query.trim() || busy) return;
      const request = ++generation.current;
      setBusy(true); setFailed(false); setHits(null);
      try {
        const data = await recallMemories({ query: query.trim(), k: 3, filters: { context_id: contextId } });
        if (generation.current === request) setHits(data.results);
      } catch {
        if (generation.current === request) setFailed(true);
      } finally {
        if (generation.current === request) setBusy(false);
      }
    }}>
      <Label htmlFor={queryId}>{t("queryLabel")}</Label>
      <div className="flex flex-col gap-2 sm:flex-row">
        <Input id={queryId} className="sm:flex-1" value={query} placeholder={t("example")} onChange={event => {
          ++generation.current; setQuery(event.target.value); setHits(null); setFailed(false); setBusy(false);
        }} />
        <Button disabled={busy || !query.trim()} type="submit" variant="outline">{busy && <InlineSpinner className="mr-2" />}{t("find")}</Button>
      </div>
      <div aria-live="polite">
        <ErrorBanner error={failed ? t("searchFailed") : null} />
        {hits?.length === 0 && <EmptyState compact icon={SearchX} title={t("noHitsTitle")} description={t("noHits")} />}
        {hits && hits.length > 0 && <ul className="list-disc pl-5">{hits.map(hit => <li key={hit.memory_id}>{hit.summary}</li>)}</ul>}
      </div>
    </form>
  </>;
}

export function GettingStarted({ scope, contexts, owner, admin, onCreateShared, onCreated }: {
  scope: string; contexts: AccessibleContext[]; owner: boolean; admin?: boolean;
  onCreateShared?: () => void; onCreated?: (context: Context) => void;
}) {
  const t = useTranslations("gettingStarted");
  const integration = useTranslations("integrationEntry");
  const panelId = useId();
  const selectId = useId();
  const button = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(() => {
    let stored: string | null = null;
    try { stored = localStorage.getItem(scope + ":guide"); } catch { /* Session-only fallback. */ }
    return guideStartsOpen(stored, contexts, readProgress(scope).step);
  });
  const focusToggle = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const focusPanel = useRef(false);
  const [selected, setSelected] = useState("");
  const [practice, setPractice] = useState(false);
  const launcher = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef(false);
  useEffect(() => {
    if (!practice && returnFocus.current) { (launcher.current ?? button.current)?.focus(); returnFocus.current = false; }
  }, [practice]);
  useEffect(() => {
    if (!open && focusToggle.current) { button.current?.focus(); focusToggle.current = false; }
    // Opening swaps the collapsed row for the panel; keep keyboard focus inside it.
    if (open && focusPanel.current) { heading.current?.focus(); focusPanel.current = false; }
  }, [open]);
  const current = contexts.find(ctx => ctx.id === selected) ?? contexts[0];
  const savedStep = readProgress(scope).step;
  const canPractice = owner && savedStep !== "ended" && (contexts.length === 0 || savedStep !== "context");
  const toggle = (next: boolean) => {
    setOpen(next);
    try { localStorage.setItem(scope + ":guide", next ? "open" : "closed"); } catch { /* Session-only fallback. */ }
    if (next) focusPanel.current = true;
    else { setPractice(false); focusToggle.current = true; }
  };
  if (!open) return <section className="mb-4 flex items-center justify-between gap-3 rounded-lg border bg-muted/40 px-4 py-2 text-sm">
    <span className="font-medium">{t("title")}</span>
    <Button ref={button} type="button" variant="link" size="sm" className="h-auto p-0" aria-expanded={false} aria-controls={panelId} onClick={() => toggle(true)}>{t("show")}</Button>
  </section>;
  return <section className="mb-5 rounded-lg border p-4">
    <h2 ref={heading} tabIndex={-1} className="text-base font-semibold focus-visible:outline-none">{t("title")}</h2>
    <div id={panelId} className="mt-3 space-y-3">
      <p className="text-sm text-muted-foreground">{t("intro")}</p>
      <Button asChild variant="link" className="h-auto p-0"><Link href="/workspace/integrations#mcp-connection">{integration("tasks.client.title")}</Link></Button>
      {current ? <div className="space-y-2">
        <Label htmlFor={selectId}>{t("choose")}</Label>
        <Select value={current.id} onValueChange={setSelected}>
          <SelectTrigger id={selectId} className="w-full bg-background text-foreground sm:max-w-sm">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {contexts.map(ctx => <SelectItem key={ctx.id} value={ctx.id}>{ctx.display_name || ctx.name}</SelectItem>)}
          </SelectContent>
        </Select>
        <GuideSearch key={current.id} contextId={current.id} />
      </div> : <EmptyState compact icon={FolderOpen} title={t("noContextsTitle")}
        description={t(admin ? "adminEmpty" : owner ? "ownerEmpty" : "noContexts")}
        actionLabel={admin ? t("createShared") : undefined} onAction={admin ? onCreateShared : undefined} />}
      <ContextualHelp topic="search" />
      {canPractice && <div>{practice ? <OnboardingCard replay onCreated={onCreated} onClose={() => { returnFocus.current = true; setPractice(false); }} /> :
        <Button ref={launcher} type="button" variant="outline" onClick={() => setPractice(true)}>{t("practice")}</Button>}</div>}
      <Button type="button" variant="ghost" aria-expanded aria-controls={panelId} onClick={() => toggle(false)}>{t("skip")}</Button>
    </div>
  </section>;
}
