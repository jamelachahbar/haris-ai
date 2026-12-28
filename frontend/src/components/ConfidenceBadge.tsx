import React from 'react';
import './ConfidenceBadge.css';

export type ConfidenceLevel = 'high' | 'medium' | 'low' | 'unknown';

export interface ConfidenceBadgeProps {
  level: ConfidenceLevel;
  compact?: boolean;
}

const LABELS: Record<ConfidenceLevel, string> = {
  high: 'High confidence',
  medium: 'Medium confidence',
  low: 'Low confidence',
  unknown: 'Confidence unknown',
};

const SHORT_LABELS: Record<ConfidenceLevel, string> = {
  high: 'High',
  medium: 'Medium',
  low: 'Low',
  unknown: 'Unknown',
};

/**
 * Parse a free-form text value (e.g. a markdown table cell) into a known
 * confidence level. Falls back to "unknown" when the value cannot be matched.
 */
export function parseConfidenceLevel(text: unknown): ConfidenceLevel {
  if (text === null || text === undefined) return 'unknown';
  const v = String(text).trim().toLowerCase();
  if (v === 'high') return 'high';
  if (v === 'medium' || v === 'med') return 'medium';
  if (v === 'low') return 'low';
  if (v === 'unknown' || v === '' || v === 'n/a' || v === '-') return 'unknown';
  return 'unknown';
}

const ConfidenceBadge: React.FC<ConfidenceBadgeProps> = ({ level, compact = false }) => {
  const safeLevel: ConfidenceLevel = ['high', 'medium', 'low', 'unknown'].includes(level)
    ? level
    : 'unknown';
  const label = compact ? SHORT_LABELS[safeLevel] : LABELS[safeLevel];
  const className = [
    'jzy-confidence-badge',
    `jzy-confidence-${safeLevel}`,
    compact ? 'jzy-confidence-compact' : '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <span className={className} title={LABELS[safeLevel]} aria-label={LABELS[safeLevel]}>
      {label}
    </span>
  );
};

export default ConfidenceBadge;
