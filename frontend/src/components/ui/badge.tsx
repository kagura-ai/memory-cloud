import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils/cn";

// Status colours mirror Alert (#957/#1646): text-first, AA in both modes.
// `default` is neutral on purpose (#3137): the primary token is brand green,
// and a chip is not an action, so it should not share the primary fill.
const neutral =
  "border-transparent bg-secondary text-secondary-foreground hover:bg-secondary/80";

const badgeVariants = cva(
  "inline-flex items-center rounded-md border px-2.5 py-0.5 text-xs font-semibold transition-colors focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2",
  {
    variants: {
      variant: {
        default: neutral,
        neutral,
        secondary: neutral,
        destructive:
          "border-transparent bg-destructive text-destructive-foreground shadow hover:bg-destructive/80",
        outline: "text-foreground",
        "primary-soft": "border-primary/30 bg-primary/10 text-primary",
        info: "border-transparent bg-blue-100 text-blue-800 dark:bg-blue-950/40 dark:text-blue-200",
        success:
          "border-transparent bg-emerald-100 text-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200",
        warning:
          "border-transparent bg-amber-100 text-amber-900 dark:bg-amber-950/40 dark:text-amber-100",
        danger:
          "border-transparent bg-red-100 text-red-800 dark:bg-red-950/40 dark:text-red-200",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  },
);

export interface BadgeProps
  extends
    React.HTMLAttributes<HTMLDivElement>,
    VariantProps<typeof badgeVariants> {}

function Badge({ className, variant, ...props }: BadgeProps) {
  return (
    <div className={cn(badgeVariants({ variant }), className)} {...props} />
  );
}

export { Badge, badgeVariants };
