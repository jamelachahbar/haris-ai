import React from 'react';
import './DeltaCell.css';

export interface DeltaCellProps {
  deltaAbs: number;
  deltaPct?: number | null;
  /**
   * Currency code hint (e.g. "USD"). Ignored when missing or set to
   * "unknown" — in that case no currency symbol is rendered.
   */
  currencyHint?: string;
}

const ABS_FORMATTER_CACHE = new Map<string, Intl.NumberFormat>();
const PCT_FORMATTER = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

function buildAbsFormatter(currency?: string): Intl.NumberFormat {
  const key = currency || '__plain__';
  const cached = ABS_FORMATTER_CACHE.get(key);
  if (cached) return cached;

  let fmt: Intl.NumberFormat;
  if (currency && currency.toLowerCase() !== 'unknown') {
    try {
      fmt = new Intl.NumberFormat(undefined, {
        style: 'currency',
        currency,
        currencyDisplay: 'narrowSymbol',
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });
    } catch {
      // Invalid currency code — fall back to plain number formatting.
      fmt = new Intl.NumberFormat(undefined, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });
    }
  } else {
    fmt = new Intl.NumberFormat(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }
  ABS_FORMATTER_CACHE.set(key, fmt);
  return fmt;
}

/**
 * Render a cost delta with sign-coloured arrow and optional percentage.
 *
 * Convention (per PRD-anomaly-intelligence Task-003):
 *   - Positive `deltaAbs` → red ▲ (overspend)
 *   - Negative `deltaAbs` → green ▼ (savings)
 *   - Zero / NaN → neutral grey =
 *
 * `deltaPct` is only rendered when it is a finite number.
 */
const DeltaCell: React.FC<DeltaCellProps> = ({ deltaAbs, deltaPct, currencyHint }) => {
  const numeric = Number.isFinite(deltaAbs) ? deltaAbs : 0;
  let direction: 'up' | 'down' | 'flat';
  let arrow: string;
  if (numeric > 0) {
    direction = 'up';
    arrow = '▲';
  } else if (numeric < 0) {
    direction = 'down';
    arrow = '▼';
  } else {
    direction = 'flat';
    arrow = '=';
  }

  const absFormatter = buildAbsFormatter(currencyHint);
  const formattedAbs = absFormatter.format(Math.abs(numeric));

  const showPct =
    deltaPct !== null && deltaPct !== undefined && Number.isFinite(deltaPct);

  return (
    <span className={`jzy-delta-cell jzy-delta-${direction}`}>
      <span className="jzy-delta-arrow" aria-hidden="true">
        {arrow}
      </span>
      <span className="jzy-delta-abs">{formattedAbs}</span>
      {showPct && (
        <span className="jzy-delta-pct">
          ({(deltaPct as number) >= 0 ? '+' : '−'}
          {PCT_FORMATTER.format(Math.abs(deltaPct as number))}%)
        </span>
      )}
    </span>
  );
};

export default DeltaCell;
