"use client";

/**
 * Client error fallback (#3084): the body both route error boundaries render.
 *
 * It records the error once (see `recordClientError`), offers a retry, and
 * shows the error's digest when there is one so a user can quote it in a
 * report. Its title is the page's heading and takes the keyboard focus, since
 * the page that held the focus (and its own heading) is gone. The thrown
 * value's message and stack are never rendered: they go to the browser
 * console only.
 *
 * It takes its copy as props because `global-error.tsx` renders outside the
 * i18n provider and resolves its strings on its own.
 */

import { useEffect, useRef } from "react";
import { RotateCcw } from "lucide-react";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { Button } from "@/components/ui/button";
import {
  errorDigest,
  recordClientError,
  type ClientErrorBoundary,
} from "@/lib/utils/clientError";

export interface ClientErrorFallbackCopy {
  title: string;
  description: string;
  retry: string;
  /** The reference line for a digest. */
  reference: (digest: string) => string;
}

interface ClientErrorFallbackProps {
  error: unknown;
  reset: () => void;
  boundary: ClientErrorBoundary;
  copy: ClientErrorFallbackCopy;
  /** Shown after the retry button (the global boundary's way home). */
  extraAction?: React.ReactNode;
}

export function ClientErrorFallback({
  error,
  reset,
  boundary,
  copy,
  extraAction,
}: ClientErrorFallbackProps) {
  const headingRef = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    recordClientError(error, boundary);
    headingRef.current?.focus();
  }, [error, boundary]);

  const digest = errorDigest(error);

  return (
    <div className="mx-auto max-w-2xl py-6" data-testid="client-error-fallback">
      <h1
        ref={headingRef}
        tabIndex={-1}
        className="mb-4 text-xl font-semibold text-gray-900 outline-none dark:text-gray-100"
      >
        {copy.title}
      </h1>
      <ErrorBanner error={copy.description} />
      {digest && (
        <p
          className="mt-3 text-xs text-gray-600 dark:text-gray-400"
          data-testid="client-error-digest"
        >
          <code className="select-all break-all">{copy.reference(digest)}</code>
        </p>
      )}
      <div className="mt-6 flex flex-wrap items-center gap-3">
        <Button type="button" onClick={() => reset()}>
          <RotateCcw aria-hidden="true" />
          {copy.retry}
        </Button>
        {extraAction}
      </div>
    </div>
  );
}
