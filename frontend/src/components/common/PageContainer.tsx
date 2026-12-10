/**
 * PageContainer Component
 *
 * Unified page container with consistent spacing and layout.
 * Issue #31: Frontend Redesign Phase 5
 *
 * #3138: the (authenticated) layout owns the page padding; this container
 * only stacks sections. `min-w-0` lets flex/grid children shrink at 390px.
 */

import { ReactNode } from 'react';
import { cn, spacing } from '@/styles/design-tokens';

interface PageContainerProps {
  children: ReactNode;
  className?: string;
}

export function PageContainer({ children, className }: PageContainerProps) {
  return (
    <div className={cn("min-w-0", spacing.section, className)}>
      {children}
    </div>
  );
}
