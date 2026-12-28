import React from 'react';
import ConfidenceBadge, { ConfidenceLevel } from './ConfidenceBadge';
import DeltaCell from './DeltaCell';
import './AnomalySummaryBanner.css';

export interface AnomalySummaryPayload {
  available: boolean;
  total_delta_abs?: number;
  max_window_delta_abs?: number;
  max_window_range?: { start?: string; end?: string };
  windows_evaluated?: number;
  currency_hint?: string;
}

export interface AnomalySummaryBannerProps {
  summary?: AnomalySummaryPayload;
  confidence?: ConfidenceLevel;
}

function formatRange(range?: { start?: string; end?: string }): string | null {
  if (!range) return null;
  const start = range.start || '';
  const end = range.end || '';
  if (!start && !end) return null;
  if (start && end && start !== end) return `${start} → ${end}`;
  return start || end;
}

/**
 * Compact banner rendered above an assistant message when the backend emits
 * an `anomaly_summary` SSE event. Returns `null` when the summary payload is
 * unavailable so callers can render the banner unconditionally.
 */
const AnomalySummaryBanner: React.FC<AnomalySummaryBannerProps> = ({ summary, confidence }) => {
  if (!summary || summary.available !== true) {
    return null;
  }

  const totalDelta = Number.isFinite(summary.total_delta_abs as number)
    ? (summary.total_delta_abs as number)
    : null;
  const maxDelta = Number.isFinite(summary.max_window_delta_abs as number)
    ? (summary.max_window_delta_abs as number)
    : null;
  const range = formatRange(summary.max_window_range);
  const currency =
    summary.currency_hint && summary.currency_hint.toLowerCase() !== 'unknown'
      ? summary.currency_hint
      : undefined;

  return (
    <div className="jzy-anomaly-summary-banner" role="status" aria-label="Anomaly cost impact summary">
      <div className="jzy-anomaly-summary-slot">
        <span className="jzy-anomaly-summary-label">Total impact</span>
        <span className="jzy-anomaly-summary-value">
          {totalDelta !== null ? (
            <DeltaCell deltaAbs={totalDelta} currencyHint={currency} />
          ) : (
            <span>—</span>
          )}
        </span>
        {summary.windows_evaluated !== undefined && (
          <span className="jzy-anomaly-summary-range">
            across {summary.windows_evaluated} window{summary.windows_evaluated === 1 ? '' : 's'}
          </span>
        )}
      </div>

      <div className="jzy-anomaly-summary-divider" />

      <div className="jzy-anomaly-summary-slot">
        <span className="jzy-anomaly-summary-label">Largest window</span>
        <span className="jzy-anomaly-summary-value">
          {maxDelta !== null ? (
            <DeltaCell deltaAbs={maxDelta} currencyHint={currency} />
          ) : (
            <span>—</span>
          )}
        </span>
        {range && <span className="jzy-anomaly-summary-range">{range}</span>}
      </div>

      <div className="jzy-anomaly-summary-divider" />

      <div className="jzy-anomaly-summary-slot">
        <span className="jzy-anomaly-summary-label">Confidence</span>
        <span className="jzy-anomaly-summary-value">
          <ConfidenceBadge level={confidence || 'unknown'} compact />
        </span>
      </div>
    </div>
  );
};

export default AnomalySummaryBanner;
