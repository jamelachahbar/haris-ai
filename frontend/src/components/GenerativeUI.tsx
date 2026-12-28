/**
 * GenerativeUI - AG-UI Inspired Dynamic Component Renderer
 * 
 * Renders custom UI components in chat based on structured
 * agent events, similar to AG-UI's tool-based generative UI.
 * 
 * When the agent sends structured data (like tool calls),
 * this component can render rich UI instead of plain text.
 */

import React, { useState, useCallback, lazy, Suspense } from 'react';
import { UIBlock } from '../utils/uiBlockParser';
import { isCompactValue, withBreakHints } from '../utils/tableText';
import type { CostKpi, CostTrendPoint } from '../api/platformApi';
import './GenerativeUI.css';

// Lazy-loaded so Recharts (used by CostTrendChart) is NOT pulled into the main
// chat bundle — it only loads when the agent actually emits a cost chart block.
const CostKpiStrip = lazy(() => import('./CostKpiStrip'));
const CostTrendChart = lazy(() => import('./CostTrendChart'));

// Re-export UIBlock for convenience
export type { UIBlock };

interface GenerativeUIProps {
  block: UIBlock;
}

// Progress/Task card
const ProgressCard: React.FC<{ data: Record<string, unknown> }> = ({ data }) => {
  const steps = (data.steps as Array<{ description: string; status?: string }>) || [];
  const title = (data.title as string) || 'Task Progress';
  
  const completedCount = steps.filter(s => s.status === 'complete').length;
  const progress = steps.length > 0 ? (completedCount / steps.length) * 100 : 0;
  
  return (
    <div className="gen-ui-card gen-ui-progress">
      <div className="gen-ui-card-header">
        <svg className="gen-ui-card-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
        <span className="gen-ui-card-title">{title}</span>
        <span className="gen-ui-progress-label">{completedCount}/{steps.length}</span>
      </div>
      <div className="gen-ui-progress-bar">
        <div className="gen-ui-progress-fill" style={{ width: `${progress}%` }} />
      </div>
      <div className="gen-ui-steps-list">
        {steps.map((step, i) => (
          <div key={i} className={`gen-ui-step gen-ui-step-${step.status || 'pending'}`}>
            <span className="gen-ui-step-icon">
              {step.status === 'complete' ? <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3"><polyline points="20 6 9 17 4 12"/></svg> : step.status === 'error' ? <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg> : <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="8"/></svg>}
            </span>
            <span>{step.description}</span>
          </div>
        ))}
      </div>
    </div>
  );
};

// Data card (key-value display)
const DataCard: React.FC<{ data: Record<string, unknown> }> = ({ data }) => {
  const title = (data.title as string) || 'Data';
  const items = (data.items as Record<string, string | number>) || {};
  const icon = (data.icon as string) || '';
  
  return (
    <div className="gen-ui-card gen-ui-data">
      <div className="gen-ui-card-header">
        {icon && <span className="gen-ui-card-icon">{icon}</span>}
        <span className="gen-ui-card-title">{title}</span>
      </div>
      <div className="gen-ui-data-grid">
        {Object.entries(items).map(([key, value]) => (
          <div key={key} className="gen-ui-data-item">
            <span className="gen-ui-data-label">{key}</span>
            <span className="gen-ui-data-value">{String(value)}</span>
          </div>
        ))}
      </div>
    </div>
  );
};

// Metric card
const MetricCard: React.FC<{ data: Record<string, unknown> }> = ({ data }) => {
  const label = (data.label as string) || 'Metric';
  const value = data.value as string | number;
  const change = data.change as number | undefined;
  const icon = (data.icon as string) || '';
  
  return (
    <div className="gen-ui-card gen-ui-metric">
      {icon && <div className="gen-ui-metric-icon">{icon}</div>}
      <div className="gen-ui-metric-content">
        <div className="gen-ui-metric-label">{label}</div>
        <div className="gen-ui-metric-value">{String(value)}</div>
        {change !== undefined && (
          <div className={`gen-ui-metric-change ${change >= 0 ? 'positive' : 'negative'}`}>
            {change >= 0 ? '↑' : '↓'} {Math.abs(change)}%
          </div>
        )}
      </div>
    </div>
  );
};

// Alert card
const AlertCard: React.FC<{ data: Record<string, unknown> }> = ({ data }) => {
  const severity = (data.severity as 'info' | 'warning' | 'error' | 'success') || 'info';
  const message = (data.message as string) || '';
  const title = (data.title as string) || '';
  
  const severityIcons: Record<string, React.ReactNode> = {
    info: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>,
    warning: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>,
    error: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>,
    success: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M22 11.08V12a10 10 0 11-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>,
  };
  
  return (
    <div className={`gen-ui-card gen-ui-alert gen-ui-alert-${severity}`}>
      <div className="gen-ui-alert-header">
        <span className="gen-ui-alert-icon">{severityIcons[severity]}</span>
        {title && <span className="gen-ui-alert-title">{title}</span>}
      </div>
      <p className="gen-ui-alert-message">{message}</p>
    </div>
  );
};

// Comparison card
const ComparisonCard: React.FC<{ data: Record<string, unknown> }> = ({ data }) => {
  const title = (data.title as string) || 'Comparison';
  const items = (data.items as Array<{ label: string; valueA: string | number; valueB: string | number }>) || [];
  const labelA = (data.labelA as string) || 'Before';
  const labelB = (data.labelB as string) || 'After';
  
  return (
    <div className="gen-ui-card gen-ui-comparison">
      <div className="gen-ui-card-header">
        <svg className="gen-ui-card-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M12 3v18"/><path d="M4 8l4-4 4 4"/><path d="M12 8l4-4 4 4"/><circle cx="8" cy="16" r="4"/><circle cx="20" cy="16" r="4"/></svg>
        <span className="gen-ui-card-title">{title}</span>
      </div>
      <div className="gen-ui-comparison-table">
        <div className="gen-ui-comparison-header">
          <span></span>
          <span>{labelA}</span>
          <span>{labelB}</span>
        </div>
        {items.map((item, i) => (
          <div key={i} className="gen-ui-comparison-row">
            <span className="gen-ui-comparison-label">{item.label}</span>
            <span className="gen-ui-comparison-value">{String(item.valueA)}</span>
            <span className="gen-ui-comparison-value">{String(item.valueB)}</span>
          </div>
        ))}
      </div>
    </div>
  );
};

// Render basic inline markdown (bold, italic, code) in table cells
const renderCellContent = (text: string): React.ReactNode => {
  if (!text) return text;
  const parts: React.ReactNode[] = [];
  let remaining = text;
  let key = 0;
  // Match **bold**, *italic*, `code` — use greedy match inside ** to handle
  // cases like **0.1%** where the non-greedy match could fail with special chars
  const inlineRe = /\*\*(.+?)\*\*|\*([^*]+?)\*|`([^`]+?)`/;
  let match: RegExpExecArray | null;
  while ((match = inlineRe.exec(remaining)) !== null) {
    if (match.index > 0) parts.push(withBreakHints(remaining.slice(0, match.index)));
    if (match[1] != null) parts.push(<strong key={key++}>{match[1]}</strong>);
    else if (match[2] != null) parts.push(<em key={key++}>{match[2]}</em>);
    else if (match[3] != null) parts.push(<code key={key++} className="gen-ui-table-code">{withBreakHints(match[3])}</code>);
    remaining = remaining.slice(match.index + match[0].length);
  }
  if (remaining) parts.push(withBreakHints(remaining));
  return parts.length === 1 ? parts[0] : parts;
};

// Table card — AG-UI structured data rendering for pipe-delimited tables
const TableCard: React.FC<{ data: Record<string, unknown> }> = ({ data }) => {
  const columns = (data.columns as string[]) || [];
  const rows = (data.rows as string[][]) || [];
  const [copied, setCopied] = useState(false);

  // Build tab-separated text (pastes cleanly into Excel / Sheets)
  const toTsv = useCallback(() => {
    const header = columns.join('\t');
    const body = rows.map(r => columns.map((_, ci) => r[ci] ?? '').join('\t'));
    return [header, ...body].join('\n');
  }, [columns, rows]);

  const handleCopy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(toTsv());
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch { /* clipboard blocked — ignore */ }
  }, [toTsv]);

  const handleExport = useCallback(() => {
    const escapeCsv = (v: string) => {
      if (v.includes(',') || v.includes('"') || v.includes('\n')) {
        return '"' + v.replace(/"/g, '""') + '"';
      }
      return v;
    };
    const header = columns.map(escapeCsv).join(',');
    const body = rows.map(r => columns.map((_, ci) => escapeCsv(r[ci] ?? '')).join(','));
    const csv = [header, ...body].join('\n');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'table-export.csv';
    a.click();
    URL.revokeObjectURL(url);
  }, [columns, rows]);

  if (columns.length === 0) return null;

  // Detect numeric columns for right-alignment
  const isNumericCol = columns.map((_, ci) =>
    rows.length > 0 && rows.every(r => {
      const v = (r[ci] ?? '').trim();
      return v === '' || v === '-' || /^[\d$€£¥,.%()+-]+$/.test(v);
    })
  );

  return (
    <div className="gen-ui-card gen-ui-table">
      <div className="gen-ui-table-toolbar">
        <span className="gen-ui-table-row-count">{rows.length} row{rows.length !== 1 ? 's' : ''}</span>
        <div className="gen-ui-table-actions">
          <button
            className="gen-ui-table-btn"
            onClick={handleCopy}
            title="Copy table to clipboard"
            aria-label="Copy table to clipboard"
          >
            {copied ? (
              <><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5"><polyline points="20 6 9 17 4 12"/></svg> Copied</>
            ) : (
              <><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/></svg> Copy</>
            )}
          </button>
          <button
            className="gen-ui-table-btn"
            onClick={handleExport}
            title="Export as CSV"
            aria-label="Export table as CSV"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Export CSV
          </button>
        </div>
      </div>
      <div className="gen-ui-table-scroll">
        <table className="gen-ui-table-el">
          <thead>
            <tr>
              {columns.map((col, ci) => (
                <th key={ci} className={isNumericCol[ci] ? 'gen-ui-num' : undefined} style={isNumericCol[ci] ? { textAlign: 'right' } : undefined}>
                  {col}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, ri) => (
              <tr key={ri}>
                {columns.map((_, ci) => (
                  <td key={ci} className={isNumericCol[ci] ? 'gen-ui-num' : isCompactValue(row[ci] ?? '') ? 'gen-ui-compact' : undefined} style={isNumericCol[ci] ? { textAlign: 'right' } : undefined}>
                    {renderCellContent(row[ci] ?? '')}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
};

// Main GenerativeUI renderer
const GenerativeUI: React.FC<GenerativeUIProps> = ({ block }) => {
  switch (block.type) {
    case 'progress':
    case 'steps':
      return <ProgressCard data={block.data} />;
    case 'data-card':
      return <DataCard data={block.data} />;
    case 'metric':
      return <MetricCard data={block.data} />;
    case 'alert':
      return <AlertCard data={block.data} />;
    case 'comparison':
      return <ComparisonCard data={block.data} />;
    case 'table':
      return <TableCard data={block.data} />;
    case 'kpi-strip': {
      // Agent passes the analyze_*_cost_kpis tool output verbatim:
      // { "title?": "...", "kpis": [ { id, name, display, status, ... } ] }
      const kpis = (block.data.kpis as CostKpi[]) || [];
      if (!Array.isArray(kpis) || kpis.length === 0) return null;
      const title = (block.data.title as string) || 'FinOps KPIs';
      return (
        <div className="gen-ui-card" style={{ padding: 12 }}>
          <div className="gen-ui-card-header" style={{ marginBottom: 8 }}>
            <span className="gen-ui-card-title">{title}</span>
          </div>
          <Suspense fallback={<div style={{ fontSize: 12, opacity: 0.7 }}>Loading KPIs…</div>}>
            <CostKpiStrip kpis={kpis} />
          </Suspense>
        </div>
      );
    }
    case 'cost-trend': {
      // { "title?": "...", "points": [ { date, effective, billed } ] }
      const points = (block.data.points as CostTrendPoint[]) || [];
      if (!Array.isArray(points) || points.length < 2) return null;
      const title = (block.data.title as string) || 'Daily cost trend';
      return (
        <div className="gen-ui-card" style={{ padding: 12 }}>
          <div className="gen-ui-card-header" style={{ marginBottom: 8 }}>
            <span className="gen-ui-card-title">{title}</span>
          </div>
          <Suspense fallback={<div style={{ fontSize: 12, opacity: 0.7 }}>Loading chart…</div>}>
            <CostTrendChart data={points} />
          </Suspense>
        </div>
      );
    }
    case 'pending': {
      // Skeleton shown while the agent is still streaming the JSON payload
      // for a UI block (opener has arrived, closer has not). Replaced by the
      // real widget on the next render tick once the closing marker streams in.
      const pendingType = (block.data.pendingType as string) || '';
      const labels: Record<string, string> = {
        'kpi-strip': 'FinOps KPIs',
        'cost-trend': 'Daily cost trend',
        'table': 'Table',
        'progress': 'Progress',
        'steps': 'Steps',
        'data-card': 'Details',
        'metric': 'Metric',
        'alert': 'Alert',
        'comparison': 'Comparison',
      };
      const title = labels[pendingType] || 'Widget';
      return (
        <div
          className="gen-ui-card gen-ui-pending"
          aria-busy="true"
          aria-label={`Rendering ${title}`}
          style={{ padding: 12 }}
        >
          <div className="gen-ui-card-header" style={{ marginBottom: 8 }}>
            <span className="gen-ui-card-title" style={{ opacity: 0.7 }}>{title}</span>
            <span className="gen-ui-pending-dot" aria-hidden="true" />
            <span className="gen-ui-pending-dot" aria-hidden="true" />
            <span className="gen-ui-pending-dot" aria-hidden="true" />
          </div>
          <div className="gen-ui-pending-grid">
            <div className="gen-ui-pending-tile" />
            <div className="gen-ui-pending-tile" />
            <div className="gen-ui-pending-tile" />
            <div className="gen-ui-pending-tile" />
          </div>
        </div>
      );
    }
    default:
      return null;
  }
};

export default GenerativeUI;
