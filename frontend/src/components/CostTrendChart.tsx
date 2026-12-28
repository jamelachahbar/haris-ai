// src/components/CostTrendChart.tsx
//
// Recharts-based interactive trend chart for the FOCUS cost dashboard.
// Renders daily cost as an area (Effective) + lines (Billed / List) with:
//   - themed hover tooltip
//   - legend
//   - brush (drag to zoom a date range)
//   - per-metric show/hide toggle chips
//
// Exposes the wrapper <div> via forwardRef so the parent can find the inner
// <svg> for PNG export. Series colors are explicit (Fluent-aligned) so the
// chart reads well in light/dark.

import { forwardRef, useMemo, useState } from 'react';
import {
  Area,
  Brush,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import type { CostTrendPoint } from '../api/platformApi';

interface Props {
  data: CostTrendPoint[];
  height?: number;
  currency?: string;
}

type MetricKey = 'effective' | 'billed' | 'list';

const METRICS: { key: MetricKey; label: string; color: string }[] = [
  { key: 'effective', label: 'Effective', color: '#0078d4' },
  { key: 'billed', label: 'Billed', color: '#8a8886' },
  { key: 'list', label: 'List', color: '#d83b01' },
];

function fmtMoney(n: number, currency = 'USD', max = 0): string {
  try {
    return n.toLocaleString(undefined, { style: 'currency', currency, maximumFractionDigits: max });
  } catch {
    return `$${n.toFixed(max)}`;
  }
}

function fmtDay(iso?: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(5, 10);
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

// Themed tooltip — Recharts' default doesn't follow Fluent tokens.
interface TooltipPayloadItem {
  dataKey?: string | number;
  name?: string;
  value?: number;
  color?: string;
}
function ChartTooltip({
  active,
  payload,
  label,
  currency,
}: {
  active?: boolean;
  payload?: TooltipPayloadItem[];
  label?: string;
  currency: string;
}) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div
      style={{
        background: 'var(--colorNeutralBackground1)',
        border: '1px solid var(--colorNeutralStroke1)',
        borderRadius: 6,
        padding: '8px 10px',
        fontSize: 12,
        boxShadow: '0 2px 8px rgba(0,0,0,0.15)',
      }}
    >
      <div style={{ fontWeight: 600, marginBottom: 4, color: 'var(--colorNeutralForeground1)' }}>
        {fmtDay(label)}
      </div>
      {payload.map((p) => (
        <div
          key={String(p.dataKey)}
          style={{ color: p.color, display: 'flex', gap: 12, justifyContent: 'space-between' }}
        >
          <span>{p.name}</span>
          <span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(p.value ?? 0, currency, 2)}</span>
        </div>
      ))}
    </div>
  );
}

// forwardRef to the wrapper div so the parent can locate the inner <svg> for
// PNG export (Recharts renders the svg inside ResponsiveContainer).
const CostTrendChart = forwardRef<HTMLDivElement, Props>(function CostTrendChart(
  { data, height = 280, currency = 'USD' },
  ref,
) {
  const [visible, setVisible] = useState<Record<MetricKey, boolean>>({
    effective: true,
    billed: false,
    list: false,
  });

  const rows = useMemo(
    () =>
      (data || [])
        .filter((d) => typeof d.effective === 'number')
        .map((d) => ({
          date: d.date ?? '',
          effective: d.effective ?? 0,
          billed: typeof d.billed === 'number' ? d.billed : undefined,
          list: (d as { list?: number }).list,
        })),
    [data],
  );

  if (rows.length < 2) {
    return (
      <div style={{ fontSize: 13, color: 'var(--colorNeutralForeground3)', padding: '8px 0' }}>
        Not enough daily data points to plot a trend.
      </div>
    );
  }

  const toggle = (k: MetricKey) => setVisible((v) => ({ ...v, [k]: !v[k] }));

  // Only offer metrics that actually have data in this dataset.
  const availableMetrics = METRICS.filter(
    (m) => m.key === 'effective' || rows.some((r) => typeof r[m.key] === 'number'),
  );

  return (
    <div ref={ref} style={{ width: '100%' }}>
      {/* metric toggle chips */}
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 8 }}>
        {availableMetrics.map((m) => (
          <button
            key={m.key}
            type="button"
            onClick={() => toggle(m.key)}
            aria-pressed={visible[m.key]}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              padding: '3px 10px',
              borderRadius: 999,
              border: `1px solid ${visible[m.key] ? m.color : 'var(--colorNeutralStroke2)'}`,
              background: visible[m.key] ? `${m.color}1a` : 'transparent',
              color: visible[m.key] ? m.color : 'var(--colorNeutralForeground3)',
              cursor: 'pointer',
              fontSize: 12,
              fontWeight: 600,
            }}
          >
            <span
              style={{
                width: 8,
                height: 8,
                borderRadius: '50%',
                background: m.color,
                opacity: visible[m.key] ? 1 : 0.3,
              }}
            />
            {m.label}
          </button>
        ))}
        <span style={{ fontSize: 11, color: 'var(--colorNeutralForeground3)', alignSelf: 'center', marginLeft: 4 }}>
          Drag the slider below to zoom a date range
        </span>
      </div>

      <ResponsiveContainer width="100%" height={height}>
        <ComposedChart data={rows} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--colorNeutralStroke2)" vertical={false} />
          <XAxis
            dataKey="date"
            tickFormatter={fmtDay}
            tick={{ fontSize: 11, fill: 'var(--colorNeutralForeground3)' }}
            stroke="var(--colorNeutralStroke2)"
            minTickGap={24}
          />
          <YAxis
            tickFormatter={(v: number) => fmtMoney(v, currency, 0)}
            tick={{ fontSize: 11, fill: 'var(--colorNeutralForeground3)' }}
            stroke="var(--colorNeutralStroke2)"
            width={64}
          />
          <Tooltip content={<ChartTooltip currency={currency} />} />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {visible.effective && (
            <Area
              type="monotone"
              dataKey="effective"
              name="Effective"
              stroke="#0078d4"
              fill="#0078d4"
              fillOpacity={0.15}
              strokeWidth={2.5}
              dot={false}
              activeDot={{ r: 4 }}
              isAnimationActive={false}
            />
          )}
          {visible.billed && (
            <Line
              type="monotone"
              dataKey="billed"
              name="Billed"
              stroke="#8a8886"
              strokeWidth={2}
              dot={false}
              connectNulls
              isAnimationActive={false}
            />
          )}
          {visible.list && (
            <Line
              type="monotone"
              dataKey="list"
              name="List"
              stroke="#d83b01"
              strokeWidth={2}
              strokeDasharray="4 3"
              dot={false}
              connectNulls
              isAnimationActive={false}
            />
          )}
          <Brush dataKey="date" height={22} travellerWidth={8} stroke="#0078d4" tickFormatter={fmtDay} />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
});

export default CostTrendChart;
