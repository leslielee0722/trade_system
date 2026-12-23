import { useState } from "react";
import type { DisplayTimezone } from "../types/navigation";
import { parseOperationalTime } from "../utils/format";

interface Props {
  value: string | null | undefined;
  tz?: DisplayTimezone;
  assumeUtc?: boolean;
  compact?: boolean;
  emptyLabel?: string;
  showRawToggle?: boolean;
}

/**
 * Displays unified operational time (default Beijing Time with timezone label),
 * flags missing-timezone timestamps as "待核验", and optionally allows toggling/viewing raw offset string.
 */
export function TimeText({
  value,
  tz = "Asia/Shanghai",
  assumeUtc = false,
  compact = true,
  emptyLabel = "待核验",
  showRawToggle = false,
}: Props) {
  const [showRaw, setShowRaw] = useState(false);
  const parsed = parseOperationalTime(value, { tz, assumeUtc, emptyLabel });
  const text = compact ? parsed.shortDisplay : parsed.fullDisplay;

  if (!parsed.raw) {
    return <span className={emptyLabel === "待核验" ? "amber mono" : "muted mono"}>{emptyLabel}</span>;
  }

  return (
    <span className="time-inline">
      <time
        dateTime={parsed.raw}
        className={`mono ${parsed.unverified ? "amber" : ""}`}
        title={`原始值: ${parsed.raw}`}
      >
        {showRaw ? parsed.raw : text}
      </time>
      {showRawToggle && parsed.hasExplicitTz && !parsed.isPureDate && (
        <button
          type="button"
          className="link-btn"
          style={{ fontSize: 11, minHeight: 22, padding: "0 4px" }}
          onClick={(e) => {
            e.stopPropagation();
            setShowRaw((v) => !v);
          }}
          title="切换查看带偏移的原始时间戳"
        >
          {showRaw ? "切回时区" : "原值"}
        </button>
      )}
    </span>
  );
}
