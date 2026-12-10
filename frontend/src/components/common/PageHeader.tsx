/**
 * PageHeader Component
 *
 * Unified page header component with title, description, and optional actions.
 * Issue #31: Frontend Redesign Phase 5
 *
 * #3138: responsive. The title column shrinks (`min-w-0`) and the actions
 * stack under it below `sm` and wrap, so a page never scrolls sideways at
 * 390px. `className` merges through tailwind-merge, so callers override the
 * margin without `!`.
 * - `breadcrumb` renders above the title row.
 * - `titleAddon` (badges, a workspace name) renders beside the h1, outside
 *   it: the heading's accessible name stays the title alone and no `<div>`
 *   ends up inside the `<h1>`.
 *   The h1 is then a flex item, so it carries `min-w-0` too: without it a
 *   single long token (a context name with no spaces) cannot wrap and runs
 *   past the column.
 */

import { ReactNode } from 'react';
import { typography } from '@/styles/design-tokens';
import { cn } from '@/lib/utils/cn';

interface PageHeaderProps {
  title: string | ReactNode;
  description?: string;
  actions?: ReactNode;
  titleAddon?: ReactNode;
  breadcrumb?: ReactNode;
  className?: string;
}

export function PageHeader({
  title,
  description,
  actions,
  titleAddon,
  breadcrumb,
  className,
}: PageHeaderProps) {
  const heading = (
    <h1
      className={cn(typography.h1, 'min-w-0 break-words text-2xl sm:text-3xl')}
    >
      {title}
    </h1>
  );
  return (
    <div className={cn('mb-6 sm:mb-8', className)}>
      {breadcrumb && <div className="mb-3 min-w-0">{breadcrumb}</div>}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          {titleAddon ? (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              {heading}
              {titleAddon}
            </div>
          ) : (
            heading
          )}
          {description && (
            <p className={cn(typography.description, 'mt-2')}>{description}</p>
          )}
        </div>
        {actions && (
          <div className="flex flex-wrap items-center gap-2 sm:shrink-0 sm:justify-end">
            {actions}
          </div>
        )}
      </div>
    </div>
  );
}
