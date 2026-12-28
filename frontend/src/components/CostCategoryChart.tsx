// src/components/CostCategoryChart.tsx
//
// Recharts horizontal bar chart of EffectiveCost by service category — the
// "where is the money going" view for the FOCUS cost dashboard. Sorted
// descending, themed tooltip, forwardRef wrapper for PNG export.

import { forwardRef, useMemo } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import type { ServiceCategoryRow } from '../api/platformApi';

interface Props {
  data: ServiceCategoryRow[];
  height?: number;
  currency?: string;
  maxBars?: number;
}

// Sequential blue ramp — darkest = biggest spender.
const COLORS = ['#004578', '#005a9e', '#0078d4', '#2b88d8', '#4fa1e0', '#71b3e8', '#9ccbf0', '#c7e0f4'];

function fmtMoney(n: number, currency = 'USD', max = 0): string {
  try {
    return n.toLocaleString(undefined, { style: 'currency', currency, maximumFractionDigits: max });
  } catch {
    return `$${n.toFixed(max)}`;
  }
}

interface TooltipPayloadItem {
  payload?: { category?: string; effective?: number; items?: number };
}
function CatTooltip({
  active,
  payload,
  currency,
}: {
  active?: boolean;
  payload?: TooltipPayloadItem[];
  currency: string;
}) {
  if (!active || !payload || payload.length === 0) return null;
  const row = payload[0].payload;
  if (!row) return null;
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
      <div style={{ fontWeight: 600, color: 'var(--colorNeutralForeground1)' }}>
        {row.category || '(uncategorized)'}
      </div>
      <div style={{ color: 'var(--colorNeutralForeground2)' }}>
        {fmtMoney(row.effective ?? 0, currency, 2)} · {row.items ?? 0} items
      </div>
    </div>
  );
}

const CostCategoryChart = forwardRef<HTMLDivElement, Props>(function CostCategoryChart(
  { data, height = 280, currency = 'USD', maxBars = 8 },
  ref,
) {
  const rows = useMemo(() => {
    const sorted = [...(data || [])]
      .map((r) => ({
        category: r.category || '(uncategorized)',
        effective: r.effective ?? 0,
        items: r.items ?? 0,
      }))
      .sort((a, b) => b.effective - a.effective);
    if (sorted.length <= maxBars) return sorted;
    // Collapse the long tail into a single "Other (N)" bar.
    const head = sorted.slice(0, maxBars - 1);
    const tail = sorted.slice(maxBars - 1);
    const tailSum = tail.reduce((s, r) => s + r.effective, 0);
    const tailItems = tail.reduce((s, r) => s + r.items, 0);
    head.push({ category: `Other (${tail.length})`, effective: tailSum, items: tailItems });
    return head;
  }, [data, maxBars]);

  if (rows.length === 0) {
    return (
      <div style={{ fontSize: 13, color: 'var(--colorNeutralForeground3)', padding: '8px 0' }}>
        No category data to chart.
      </div>
    );
  }

  return (
    <div ref={ref} style={{ width: '100%' }}>
      <ResponsiveContainer width="100%" height={Math.max(height, rows.length * 30 + 40)}>
        <BarChart data={rows} layout="vertical" margin={{ top: 4, right: 24, bottom: 4, left: 8 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--colorNeutralStroke2)" horizontal={false} />
          <XAxis
            type="number"
            tickFormatter={(v: number) => fmtMoney(v, currency, 0)}
            tick={{ fontSize: 11, fill: 'var(--colorNeutralForeground3)' }}
            stroke="var(--colorNeutralStroke2)"
          />
          <YAxis
            type="category"
            dataKey="category"
            width={150}
            tick={{ fontSize: 11, fill: 'var(--colorNeutralForeground2)' }}
            stroke="var(--colorNeutralStroke2)"
          />
          <Tooltip content={<CatTooltip currency={currency} />} cursor={{ fill: 'var(--colorNeutralBackground2)' }} />
          <Bar dataKey="effective" name="Effective" radius={[0, 4, 4, 0]} isAnimationActive={false}>
            {rows.map((_, i) => (
              <Cell key={i} fill={COLORS[Math.min(i, COLORS.length - 1)]} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
});

export default CostCategoryChart;
