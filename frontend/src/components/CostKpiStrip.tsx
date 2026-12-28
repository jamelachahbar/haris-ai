// src/components/CostKpiStrip.tsx
//
// FinOps KPI strip for the FOCUS cost dashboard. Renders status-colored cards
// (🟢🟡🔴) grouped by FinOps domain. Pure presentation — the numbers come from
// the backend `analyze_cost_kpis` / summary `kpis`, never recomputed here
// (single source of truth shared with the agent).
//
// Built on the design-system `.kpi-*` classes (Panels.css), which derive from
// the same Fluent tokens as `.panel-stat` and use Fluent palette tokens for
// status color — so it themes correctly in light/dark/high-contrast.

import type { CostKpi, KpiStatus } from '../api/platformApi';
import '../pages/Panels.css';

interface Props {
  kpis: CostKpi[];
}

const STATUS_LABEL: Record<KpiStatus, string> = {
  green: 'Healthy',
  yellow: 'Watch',
  red: 'Action',
  info: 'Info',
  na: 'N/A',
};

/** Backend KPI payloads have drifted across tool versions (name vs label vs
 * title, display vs value_display vs value). Resolve the common variants so a
 * schema mismatch degrades gracefully instead of rendering an empty card. */
function resolveName(kpi: CostKpi): string {
  const k = kpi as unknown as Record<string, unknown>;
  const candidate = kpi.name ?? k.label ?? k.title ?? k.id;
  return typeof candidate === 'string' ? candidate.trim() : '';
}

function resolveDisplay(kpi: CostKpi): string {
  const k = kpi as unknown as Record<string, unknown>;
  const candidate = kpi.display ?? k.value_display ?? k.formatted ?? kpi.value;
  if (candidate === null || candidate === undefined) return '';
  return String(candidate).trim();
}

/** Map the many status spellings backends use onto our 5 KpiStatus values.
 * Without this everything falls back to `info` (the blue "INFO" chip). */
function resolveStatus(kpi: CostKpi): KpiStatus {
  const k = kpi as unknown as Record<string, unknown>;
  const raw = String(kpi.status ?? k.severity ?? k.level ?? k.health ?? '')
    .trim()
    .toLowerCase();
  const map: Record<string, KpiStatus> = {
    green: 'green', healthy: 'green', ok: 'green', good: 'green', pass: 'green', success: 'green',
    yellow: 'yellow', watch: 'yellow', warn: 'yellow', warning: 'yellow', caution: 'yellow',
    red: 'red', action: 'red', critical: 'red', alert: 'red', bad: 'red', fail: 'red', danger: 'red',
    na: 'na', 'n/a': 'na', unknown: 'na', none: 'na',
    info: 'info',
  };
  return map[raw] ?? 'info';
}

/** Build the hover tooltip from whatever explanatory fields the backend sent.
 * Tolerates variant field names (description vs detail, etc.) and preserves
 * the original format (no wrapping prefixes like "Formula:" unless sent by backend).
 */
function resolveTooltip(kpi: CostKpi): string {
  const k = kpi as unknown as Record<string, unknown>;
  const detail = kpi.detail ?? k.description ?? k.tooltip ?? k.help ?? k.note;
  const formula = kpi.formula ?? k.calc ?? k.expression;
  const thresholds = kpi.thresholds ?? k.threshold ?? k.target;
  return [detail, formula && `Formula: ${formula}`, thresholds]
    .filter(Boolean)
    .join('\n');
}

function KpiCard({ kpi }: { kpi: CostKpi }) {
  const status = resolveStatus(kpi);
  const name = resolveName(kpi);
  const display = resolveDisplay(kpi);
  const tooltip = resolveTooltip(kpi);
  const muted = kpi.computable === false || display === '';
  return (
    <div
      className={`kpi-card kpi-card--${status}`}
      title={tooltip || undefined}
    >
      <div className="kpi-card__head">
        <span className="kpi-card__label">{name}</span>
        <span className="kpi-card__chip">{STATUS_LABEL[status]}</span>
      </div>
      <div className={`kpi-card__value${muted ? ' kpi-card__value--muted' : ''}`}>
        {muted ? '—' : display}
      </div>
      {kpi.category && <div className="kpi-card__category">{kpi.category}</div>}
    </div>
  );
}

export default function CostKpiStrip({ kpis }: Props) {
  if (!kpis || kpis.length === 0) return null;

  // TEMP DIAGNOSTIC: log the raw KPI payload once so we can confirm exactly
  // which fields the backend emits (status / detail / formula). Remove once the
  // backend schema is verified. Guarded to dev only.
  if (import.meta.env.DEV) {
    console.debug('[CostKpiStrip] raw kpis payload:', JSON.parse(JSON.stringify(kpis)));
  }

  // Drop cards that have no usable label — an empty shell is worse than nothing
  // and signals a backend schema mismatch (see resolveName/resolveDisplay).
  const renderable = kpis.filter((k) => resolveName(k) !== '');
  if (renderable.length === 0) return null;

  // Show computable KPIs first, then any N/A ones (so the strip leads with signal).
  const ordered = [...renderable].sort((a, b) => {
    const rank = (k: CostKpi) => (k.status === 'na' ? 1 : 0);
    return rank(a) - rank(b);
  });

  return (
    <div className="kpi-strip">
      {ordered.map((k) => (
        <KpiCard key={k.id} kpi={k} />
      ))}
    </div>
  );
}
