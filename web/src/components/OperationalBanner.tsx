import { AlertTriangle, ArrowRight, RefreshCw, ShieldCheck } from "lucide-react";
import type { CrossPageContext, PrimaryPage } from "../types/navigation";
import type { OperationalBannerItem } from "../utils/events";

interface Props {
  banner: OperationalBannerItem;
  currentPage: PrimaryPage;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onRetrySnapshot?: () => void;
  retrying?: boolean;
}

export function OperationalBanner({
  banner,
  currentPage,
  onNavigate,
  onRetrySnapshot,
  retrying = false,
}: Props) {
  const toneClass = banner.tone === "ok" ? "ok" : banner.tone === "warn" ? "old" : "";
  const colorClass = banner.tone === "ok" ? "green" : banner.tone === "warn" ? "amber" : "red";
  const showJump = currentPage !== banner.targetPage || Boolean(banner.context?.section);

  return (
    <section
      role={banner.tone === "ok" ? "status" : "alert"}
      className={`alert-card ${toneClass}`}
      aria-live="polite"
    >
      <div className={`alert-card-body ${colorClass}`}>
        {banner.tone === "ok" ? (
          <ShieldCheck size={22} style={{ marginTop: 2 }} />
        ) : (
          <AlertTriangle size={22} style={{ marginTop: 2 }} />
        )}
        <div>
          <h2>{banner.heading}</h2>
          <p>{banner.detail}</p>
          {banner.historicalNote && (
            <p style={{ color: "var(--amber)", marginTop: 5, fontWeight: 500 }}>
              {banner.historicalNote}
            </p>
          )}
        </div>
      </div>

      <div className="alert-card-actions">
        {banner.showRetrySnapshot && onRetrySnapshot && (
          <button
            type="button"
            className="btn btn-warn"
            disabled={retrying}
            onClick={onRetrySnapshot}
          >
            <RefreshCw size={13} /> {retrying ? "重试中..." : "重试只读快照"}
          </button>
        )}
        {showJump && !(currentPage === banner.targetPage && currentPage === "risk" && !banner.context?.instId) && (
          <button
            type="button"
            className={`btn ${
              banner.tone === "ok"
                ? "btn-success"
                : banner.tone === "warn"
                ? "btn-warn"
                : "btn-danger"
            }`}
            onClick={() => onNavigate(banner.targetPage, banner.context)}
          >
            {banner.ctaLabel} <ArrowRight size={14} />
          </button>
        )}
      </div>
    </section>
  );
}
