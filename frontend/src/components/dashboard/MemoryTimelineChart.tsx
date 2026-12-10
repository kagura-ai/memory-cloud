"use client";

import { useTranslations, useLocale } from "next-intl";
import { Card, CardContent } from "@/components/ui/card";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Calendar } from "lucide-react";
import {
  LineChart,
  Line,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
} from "recharts";
import { formatDate, formatShortDate } from "@/lib/utils/datetime";
import { useAuth } from "@/contexts/AuthContext";
import type { MemoryTimelineResponse } from "@/lib/api/workspaces";

interface MemoryTimelineChartProps {
  timeline: MemoryTimelineResponse;
  onDaysChange: (days: 7 | 30) => void;
  days: 7 | 30;
}

export function MemoryTimelineChart({
  timeline,
  onDaysChange,
  days,
}: MemoryTimelineChartProps) {
  const t = useTranslations("workspace");
  const { user: authUser } = useAuth();
  const locale = useLocale();

  return (
    <div className="mb-6">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-xl sm:text-2xl font-bold text-gray-900 dark:text-gray-100 flex items-center gap-2">
          <Calendar className="h-6 w-6" />
          {t("memoryTimeline")}
        </h2>
        <ToggleGroup
          type="single"
          value={String(days)}
          onValueChange={(value) => {
            // Radix reports "" when the checked item is clicked again.
            if (value === "7" || value === "30")
              onDaysChange(Number(value) as 7 | 30);
          }}
          aria-label={t("timelinePeriod")}
        >
          {([7, 30] as const).map((n) => (
            <ToggleGroupItem
              key={n}
              value={String(n)}
              className="h-8 px-3 text-xs"
            >
              {n} {t("days")}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
      </div>

      <Card>
        <CardContent className="pt-6">
          <ResponsiveContainer width="100%" height={300}>
            <LineChart data={timeline.daily_counts}>
              <CartesianGrid strokeDasharray="3 3" />
              <XAxis
                dataKey="date"
                minTickGap={16}
                tickFormatter={(date) =>
                  formatShortDate(date, authUser?.timezone, locale)
                }
              />
              <YAxis />
              <Tooltip
                labelFormatter={(date) =>
                  formatDate(date, authUser?.timezone, locale)
                }
              />
              <Line
                type="monotone"
                dataKey="count"
                stroke="#3b82f6"
                strokeWidth={2}
                name={t("memoriesCreated")}
                dot={{ fill: "#3b82f6", r: 3 }}
              />
            </LineChart>
          </ResponsiveContainer>
        </CardContent>
      </Card>
    </div>
  );
}
