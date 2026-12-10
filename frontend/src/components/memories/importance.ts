/**
 * Importance scale shared by the memories table and the detail dialog (#3139).
 *
 * One hue at three strengths: High is the primary tint, Medium an outline,
 * Low a muted label. Red stays reserved for destructive actions and errors.
 */
import type { BadgeProps } from "@/components/ui/badge";

export type ImportanceLevel = "high" | "medium" | "low";

export const IMPORTANCE_HIGH = 0.8;
export const IMPORTANCE_MEDIUM = 0.5;

export function importanceLevel(score: number): ImportanceLevel {
  if (score >= IMPORTANCE_HIGH) return "high";
  if (score >= IMPORTANCE_MEDIUM) return "medium";
  return "low";
}

export function importanceBadgeProps(
  level: ImportanceLevel,
): Pick<BadgeProps, "variant" | "className"> {
  switch (level) {
    case "high":
      return { variant: "primary-soft", className: "font-medium" };
    case "medium":
      return { variant: "outline", className: "font-medium" };
    case "low":
      return {
        variant: "outline",
        className: "border-transparent font-medium text-muted-foreground",
      };
  }
}
