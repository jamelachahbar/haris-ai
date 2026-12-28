// src/pages/CostPanel.tsx
//
// FOCUS cost ingestion (offline / snapshot).
// Upload a FOCUS-format cost & usage export (Parquet or CSV) and analyze it
// with no live cloud connection. Backs /api/ingest/*. The four FOCUS cost
// metrics (Billed / Effective / List / Contracted) are surfaced distinctly so
// you can see commitment/negotiated savings, not just one blended number.

import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button, Spinner, Tooltip } from '@fluentui/react-components';
import {
  ArrowClockwise24Regular,
  ArrowDownload24Regular,
  ArrowUpload24Regular,
  Chat24Regular,
  Delete24Regular,
  DocumentPdf24Regular,
  DocumentTable24Regular,
  Image24Regular,
} from '@fluentui/react-icons';
import {
  costApi,
  type CostDataset,
  type CostSummary,
  type IngestResult,
  type LiveKpisResponse,
} from '../api/platformApi';
import CostTrendChart from '../components/CostTrendChart';
import CostCategoryChart from '../components/CostCategoryChart';
import CostKpiStrip from '../components/CostKpiStrip';
import './Panels.css';
import type { ApiErrorLike } from '../utils/apiError';

function money(n: number | undefined, currency = 'USD'): string {
  const v = typeof n === 'number' ? n : 0;
  try {
    return v.toLocaleString(undefined, { style: 'currency', currency });
  } catch {
    return `$${v.toFixed(2)}`;
  }
}

function triggerDownload(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export default function CostPanel() {
  const [datasets, setDatasets] = useState<CostDataset[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [summary, setSummary] = useState<CostSummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastResult, setLastResult] = useState<IngestResult | null>(null);
  const [persistEnabled, setPersistEnabled] = useState<boolean | null>(null);
  // Live Azure spend KPIs (FinOps Hub / ADX) — independent of uploads.
  const [liveKpis, setLiveKpis] = useState<LiveKpisResponse | null>(null);
  const [liveDays, setLiveDays] = useState(30);
  const [liveLoading, setLiveLoading] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const navigate = useNavigate();
  const trendChartRef = useRef<HTMLDivElement>(null);
  const categoryChartRef = useRef<HTMLDivElement>(null);
  const dashboardRef = useRef<HTMLDivElement>(null);
  // Track WHICH dashboard export is running so only the clicked button shows a
  // spinner (a single boolean would light up both buttons at once).
  const [dashExport, setDashExport] = useState<'png' | 'pdf' | null>(null);

  // Hand off to chat: stash a prompt + navigate to a fresh chat that
  // auto-sends it (ChatWindow reads sessionStorage on mount). Lets the user
  // jump straight from an uploaded dataset into an analysis conversation.
  const analyzeInChat = useCallback(
    (dataset: CostDataset) => {
      const label = dataset.name || dataset.datasetId;
      const prompt =
        `Analyze my uploaded cost dataset "${label}" (datasetId ${dataset.datasetId}). ` +
        `Give me the spend breakdown by service category across the FOCUS cost metrics ` +
        `(EffectiveCost vs ListCost), call out the biggest cost drivers, and flag any ` +
        `commitment savings opportunities.`;
      sessionStorage.setItem('pendingChatPrompt', prompt);
      navigate('/chat?new=' + Date.now());
    },
    [navigate],
  );

  // Export the spend summary (totals + by-category + daily trend) as a CSV the
  // user can drop into Excel. Dependency-free.
  const exportCsv = useCallback(() => {
    if (!summary) return;
    const lines: string[] = [];
    lines.push('Metric,Value');
    lines.push(`Effective cost,${summary.total_effective_cost}`);
    lines.push(`Billed cost,${summary.total_billed_cost}`);
    lines.push(`List cost,${summary.total_list_cost}`);
    lines.push(`Savings vs list,${summary.estimated_savings_vs_list}`);
    if (summary.kpis?.length) {
      lines.push('');
      lines.push('KPI,Value,Status,Category,Formula');
      for (const k of summary.kpis) {
        const esc = (s?: string) => `"${(s ?? '').replace(/"/g, '""')}"`;
        lines.push(`${esc(k.name)},${esc(k.display)},${k.status},${esc(k.category)},${esc(k.formula)}`);
      }
    }
    lines.push('');
    lines.push('Service category,Effective,Billed,List,Items');
    for (const r of summary.by_service_category) {
      const cat = `"${(r.category ?? 'uncategorized').replace(/"/g, '""')}"`;
      lines.push(`${cat},${r.effective ?? 0},${r.billed ?? 0},${r.list ?? 0},${r.items ?? 0}`);
    }
    if (summary.daily_trend?.length) {
      lines.push('');
      lines.push('Date,Effective,Billed');
      for (const p of summary.daily_trend) {
        lines.push(`${p.date ?? ''},${p.effective ?? 0},${p.billed ?? 0}`);
      }
    }
    const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' });
    triggerDownload(blob, `cost-summary-${summary.datasetId}.csv`);
  }, [summary]);

  // Rasterize a chart's SVG to a PNG. Recharts renders an <svg> inside the
  // wrapper div passed by ref. SVG presentation attributes that use CSS vars
  // (var(--token)) don't resolve in a detached clone, so we resolve them to
  // concrete colors from the live theme before rasterizing. Dependency-free.
  const exportChartPng = useCallback(
    (container: HTMLDivElement | null, filename: string) => {
      const svg = container?.querySelector('svg');
      if (!svg) return;

      const rect = svg.getBoundingClientRect();
      const w = Math.max(1, Math.round(rect.width || 720));
      const h = Math.max(1, Math.round(rect.height || 280));

      // Resolve CSS custom properties from the live theme so the detached SVG
      // keeps its colors. Handles `var(--token)` and `var(--token, fallback)`.
      const probe = getComputedStyle(document.body);
      const resolveVars = (xml: string): string =>
        xml.replace(/var\(\s*(--[\w-]+)\s*(?:,\s*([^)]+))?\)/g, (_m, token: string, fallback?: string) => {
          const val = probe.getPropertyValue(token).trim();
          return val || (fallback ? fallback.trim() : '#000');
        });

      const clone = svg.cloneNode(true) as SVGSVGElement;
      clone.setAttribute('width', String(w));
      clone.setAttribute('height', String(h));
      clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
      const xml = resolveVars(new XMLSerializer().serializeToString(clone));
      const svgBlob = new Blob([xml], { type: 'image/svg+xml;charset=utf-8' });
      const url = URL.createObjectURL(svgBlob);

      const img = new Image();
      img.onload = () => {
        const scale = 2; // crisp on hi-dpi
        const canvas = document.createElement('canvas');
        canvas.width = w * scale;
        canvas.height = h * scale;
        const ctx = canvas.getContext('2d');
        if (ctx) {
          ctx.fillStyle = '#ffffff';
          ctx.fillRect(0, 0, canvas.width, canvas.height);
          ctx.scale(scale, scale);
          ctx.drawImage(img, 0, 0);
          canvas.toBlob((blob) => {
            if (blob) triggerDownload(blob, filename);
            URL.revokeObjectURL(url);
          }, 'image/png');
        }
      };
      img.onerror = () => URL.revokeObjectURL(url);
      img.src = url;
    },
    [],
  );

  const exportTrendPng = useCallback(
    () => exportChartPng(trendChartRef.current, `cost-trend-${summary?.datasetId ?? 'dataset'}.png`),
    [exportChartPng, summary],
  );
  const exportCategoryPng = useCallback(
    () => exportChartPng(categoryChartRef.current, `cost-by-category-${summary?.datasetId ?? 'dataset'}.png`),
    [exportChartPng, summary],
  );

  // Render the WHOLE dashboard card (KPIs + both charts + table) to a canvas
  // via html2canvas, then either download it as a PNG or place it into a PDF
  // (jsPDF). Both libs are lazy-imported so they only load when an export is
  // actually triggered — keeping them out of even the Cost panel's initial JS.
  const renderDashboardCanvas = useCallback(async (): Promise<HTMLCanvasElement | null> => {
    const node = dashboardRef.current;
    if (!node) return null;
    const { default: html2canvas } = await import('html2canvas');
    // Resolve the panel's background so the capture isn't transparent.
    const bg = getComputedStyle(document.body).getPropertyValue('--colorNeutralBackground1').trim() || '#ffffff';
    return html2canvas(node, {
      backgroundColor: bg || '#ffffff',
      scale: 2, // hi-dpi crispness
      useCORS: true,
      logging: false,
      // Skip the export toolbar buttons themselves in the capture.
      ignoreElements: (el) => el.getAttribute('data-export-ignore') === 'true',
    });
  }, []);

  const exportDashboardPng = useCallback(async () => {
    setDashExport('png');
    try {
      const canvas = await renderDashboardCanvas();
      if (!canvas) return;
      canvas.toBlob((blob) => {
        if (blob) triggerDownload(blob, `cost-dashboard-${summary?.datasetId ?? 'dataset'}.png`);
      }, 'image/png');
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.message || 'Dashboard PNG export failed');
    } finally {
      setDashExport(null);
    }
  }, [renderDashboardCanvas, summary]);

  const exportDashboardPdf = useCallback(async () => {
    setDashExport('pdf');
    try {
      const canvas = await renderDashboardCanvas();
      if (!canvas) return;
      const { jsPDF } = await import('jspdf');
      const imgData = canvas.toDataURL('image/png');
      // Portrait A4; fit the capture to the page width, paginate if taller.
      const pdf = new jsPDF({ orientation: 'portrait', unit: 'pt', format: 'a4' });
      const pageW = pdf.internal.pageSize.getWidth();
      const pageH = pdf.internal.pageSize.getHeight();
      const margin = 24;
      const imgW = pageW - margin * 2;
      const imgH = (canvas.height / canvas.width) * imgW;

      // Title header.
      pdf.setFontSize(14);
      pdf.text('Cost Analysis (FOCUS)', margin, margin + 4);
      pdf.setFontSize(9);
      pdf.setTextColor(120);
      const ds = datasets.find((x) => x.datasetId === selected);
      const label = ds?.name || selected || 'dataset';
      const sub = `${label} · exported ${new Date().toLocaleString()}`;
      pdf.text(sub, margin, margin + 18);

      let y = margin + 30;
      let remaining = imgH;
      let sy = 0; // source y offset (in image px) for pagination
      const usableH = pageH - y - margin;

      if (imgH <= usableH) {
        pdf.addImage(imgData, 'PNG', margin, y, imgW, imgH);
      } else {
        // Slice the tall image across multiple pages.
        const pxPerPt = canvas.width / imgW;
        while (remaining > 0) {
          const sliceH = Math.min(usableH, remaining);
          const sliceSrcH = sliceH * pxPerPt;
          const sliceCanvas = document.createElement('canvas');
          sliceCanvas.width = canvas.width;
          sliceCanvas.height = sliceSrcH;
          const sctx = sliceCanvas.getContext('2d');
          if (sctx) {
            sctx.drawImage(canvas, 0, sy, canvas.width, sliceSrcH, 0, 0, canvas.width, sliceSrcH);
            pdf.addImage(sliceCanvas.toDataURL('image/png'), 'PNG', margin, y, imgW, sliceH);
          }
          remaining -= sliceH;
          sy += sliceSrcH;
          if (remaining > 0) {
            pdf.addPage();
            y = margin;
          }
        }
      }
      pdf.save(`cost-dashboard-${summary?.datasetId ?? 'dataset'}.pdf`);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.message || 'Dashboard PDF export failed');
    } finally {
      setDashExport(null);
    }
  }, [renderDashboardCanvas, summary, datasets, selected]);

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [ds, health] = await Promise.all([costApi.listDatasets(), costApi.health()]);
      setDatasets(ds.datasets);
      setPersistEnabled(health.persistence_enabled);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Failed to load datasets');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  // The post-upload banner (`lastResult`) duplicates the dataset row visually
  // once the list refresh lands. Auto-dismiss it as soon as the matching
  // dataset shows up in `datasets`, so there's only one card per file.
  useEffect(() => {
    if (!lastResult?.dataset_id) return;
    if (datasets.some((d) => d.datasetId === lastResult.dataset_id)) {
      const t = setTimeout(() => setLastResult(null), 2500);
      return () => clearTimeout(t);
    }
  }, [lastResult, datasets]);

  const loadLiveKpis = useCallback(async (days: number) => {
    setLiveLoading(true);
    try {
      setLiveKpis(await costApi.liveKpis(days));
    } catch (err) {
      const e = err as ApiErrorLike;
      // Non-fatal: live KPIs are a bonus panel; surface nothing intrusive.
      setLiveKpis({ available: false, days_back: days, kpis: [], message: e?.message || 'Failed to load live KPIs' });
    } finally {
      setLiveLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadLiveKpis(liveDays);
  }, [loadLiveKpis, liveDays]);

  const openSummary = useCallback(async (datasetId: string) => {
    setSelected(datasetId);
    setSummary(null);
    setBusy(true);
    setError(null);
    try {
      setSummary(await costApi.summary(datasetId));
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Failed to load summary');
    } finally {
      setBusy(false);
    }
  }, []);

  const handleFile = async (file: File) => {
    setUploading(true);
    setError(null);
    setLastResult(null);
    try {
      const result = await costApi.uploadFile(file, file.name);
      setLastResult(result);
      await reload();
      if (result.dataset_id) await openSummary(result.dataset_id);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Upload failed');
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };  const handleDelete = async (datasetId: string) => {
    if (!window.confirm('Delete this dataset and all its cost rows? This cannot be undone.')) return;
    setBusy(true);
    try {
      await costApi.remove(datasetId);
      if (selected === datasetId) {
        setSelected(null);
        setSummary(null);
      }
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Delete failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel-page">
      <div className="panel-header">
        <h1>Cost Analysis (FOCUS)</h1>
        <p>
          Upload a FOCUS-format cost &amp; usage export (Parquet or CSV) to analyze it offline —
          no live cloud connection required. Export FOCUS data from Azure Cost Management, AWS, or
          Google Cloud, then drop the file here.
        </p>
      </div>

      {persistEnabled === false && (
        <div className="panel-error">
          Durable persistence is disabled on the server (set <code>COST_BACKEND=cosmos</code>).
          Uploads will be validated but not stored.
        </div>
      )}

      {/* Live Azure spend KPIs (FinOps Hub / ADX) — independent of uploads. */}
      <div className="panel-card">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <h2 style={{ margin: 0 }}>Live Azure FinOps KPIs</h2>
          <span style={{ fontSize: 12, color: 'var(--colorNeutralForeground3)' }}>
            from your FinOps Hub — last
          </span>
          <select
            value={liveDays}
            onChange={(e) => setLiveDays(parseInt(e.target.value, 10))}
            style={{
              fontSize: 12,
              padding: '2px 6px',
              borderRadius: 6,
              border: '1px solid var(--colorNeutralStroke2)',
              background: 'var(--colorNeutralBackground1)',
              color: 'var(--colorNeutralForeground1)',
            }}
          >
            {[7, 30, 60, 90].map((d) => (
              <option key={d} value={d}>{d} days</option>
            ))}
          </select>
          <div style={{ flex: 1 }} />
          <Button
            appearance="subtle"
            icon={liveLoading ? <Spinner size="tiny" /> : <ArrowClockwise24Regular />}
            onClick={() => loadLiveKpis(liveDays)}
            disabled={liveLoading}
          >
            Refresh
          </Button>
        </div>

        {liveLoading && !liveKpis ? (
          <div className="panel-empty"><Spinner size="small" label="Computing live KPIs…" /></div>
        ) : liveKpis && liveKpis.available && liveKpis.kpis.length > 0 ? (
          <CostKpiStrip kpis={liveKpis.kpis} />
        ) : (
          <div className="panel-empty" style={{ fontSize: 13 }}>
            {liveKpis && !liveKpis.available
              ? 'Live FinOps Hub (ADX) is not configured — upload a FOCUS file below to compute KPIs from a snapshot instead.'
              : (liveKpis?.message || 'No live cost data available for this period.')}
          </div>
        )}
      </div>

      <div className="panel-card">
        <div className="panel-toolbar">
          <input
            ref={fileInputRef}
            type="file"
            accept=".parquet,.csv"
            style={{ display: 'none' }}
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void handleFile(f);
            }}
          />
          <Button
            appearance="primary"
            icon={uploading ? <Spinner size="tiny" /> : <ArrowUpload24Regular />}
            onClick={() => fileInputRef.current?.click()}
            disabled={uploading || busy}
          >
            {uploading ? 'Uploading…' : 'Upload FOCUS file'}
          </Button>
          <Button
            appearance="subtle"
            icon={<ArrowClockwise24Regular />}
            onClick={reload}
            disabled={loading || uploading}
          >
            Refresh
          </Button>
        </div>

        {lastResult && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              padding: '6px 10px',
              borderRadius: 6,
              background: 'var(--colorPaletteGreenBackground1, #f1faf1)',
              color: 'var(--colorPaletteGreenForeground1, #0e700e)',
              fontSize: 13,
            }}
            role="status"
          >
            <span>
              Upload complete — {lastResult.rows_ingested} ingested
              {lastResult.rows_failed > 0 ? `, ${lastResult.rows_failed} failed` : ''}
              {lastResult.persisted ? ' · persisted' : ' · NOT persisted'}
            </span>
            {lastResult.rows_failed > 0 && lastResult.errors.length > 0 && (
              <span style={{ color: 'var(--colorPaletteRedForeground1)', fontSize: 12 }}>
                (first error row {lastResult.errors[0].row}: {lastResult.errors[0].error})
              </span>
            )}
            <div style={{ flex: 1 }} />
            <Button
              appearance="subtle"
              size="small"
              onClick={() => setLastResult(null)}
              aria-label="Dismiss"
            >
              Dismiss
            </Button>
          </div>
        )}

        {error && <div className="panel-error">{error}</div>}

        {loading ? (
          <div className="panel-empty"><Spinner size="small" label="Loading datasets…" /></div>
        ) : datasets.length === 0 ? (
          <div className="panel-empty">
            <div>No cost datasets yet.</div>
            <div style={{ fontSize: 12 }}>Upload a FOCUS Parquet or CSV export to get started.</div>
          </div>
        ) : (
          <div className="panel-list">
            {datasets.map((d) => (
              <div className="panel-list__row" key={d.datasetId}>
                <div className="panel-list__row-head">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                    <DocumentTable24Regular />
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                        {d.name || d.datasetId}
                      </div>
                      <div className="panel-list__row-meta">
                        {d.rows_ingested ?? 0} rows · FOCUS v{d.focus_version || '?'}
                        {d.created_at ? ` · ${new Date(d.created_at).toLocaleString()}` : ''}
                      </div>
                    </div>
                  </div>
                  <div className="panel-list__row-actions">
                    <Button appearance="subtle" onClick={() => openSummary(d.datasetId)} disabled={busy}>
                      Analyze
                    </Button>
                    <Tooltip content="Analyze in chat" relationship="label">
                      <Button
                        appearance="subtle"
                        icon={<Chat24Regular />}
                        onClick={() => analyzeInChat(d)}
                        disabled={busy}
                      />
                    </Tooltip>
                    <Tooltip content="Delete" relationship="label">
                      <Button
                        appearance="subtle"
                        icon={<Delete24Regular />}
                        onClick={() => handleDelete(d.datasetId)}
                        disabled={busy}
                      />
                    </Tooltip>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {selected && (
        <div className="panel-card" ref={dashboardRef}>
          <div
            style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}
            data-export-ignore="true"
          >
            <h2 style={{ margin: 0 }}>Spend summary</h2>
            <div style={{ flex: 1 }} />
            <Tooltip content="Export summary as CSV" relationship="label">
              <Button
                appearance="subtle"
                icon={<ArrowDownload24Regular />}
                onClick={exportCsv}
                disabled={!summary}
              >
                CSV
              </Button>
            </Tooltip>
            <Tooltip content="Export whole dashboard as PNG" relationship="label">
              <Button
                appearance="subtle"
                icon={dashExport === 'png' ? <Spinner size="tiny" /> : <Image24Regular />}
                onClick={exportDashboardPng}
                disabled={!summary || dashExport !== null}
              >
                Dashboard PNG
              </Button>
            </Tooltip>
            <Tooltip content="Export whole dashboard as PDF" relationship="label">
              <Button
                appearance="subtle"
                icon={dashExport === 'pdf' ? <Spinner size="tiny" /> : <DocumentPdf24Regular />}
                onClick={exportDashboardPdf}
                disabled={!summary || dashExport !== null}
              >
                PDF
              </Button>
            </Tooltip>
            <Button
              appearance="primary"
              icon={<Chat24Regular />}
              onClick={() => {
                const ds = datasets.find((x) => x.datasetId === selected);
                if (ds) analyzeInChat(ds);
                else analyzeInChat({ datasetId: selected, id: selected } as CostDataset);
              }}
            >
              Analyze in chat
            </Button>
          </div>
          {busy && !summary ? (
            <div className="panel-empty"><Spinner size="small" label="Aggregating…" /></div>
          ) : summary ? (
            <>
              {summary.kpis && summary.kpis.length > 0 && (
                <>
                  <h3 style={{ margin: '4px 0' }}>FinOps KPIs</h3>
                  <CostKpiStrip kpis={summary.kpis} />
                </>
              )}

              <div className="panel-grid">
                <div className="panel-stat">
                  <div className="panel-stat__label">Effective cost (amortized)</div>
                  <div className="panel-stat__value">{money(summary.total_effective_cost)}</div>
                </div>
                <div className="panel-stat">
                  <div className="panel-stat__label">Billed cost (invoiced)</div>
                  <div className="panel-stat__value">{money(summary.total_billed_cost)}</div>
                </div>
                <div className="panel-stat">
                  <div className="panel-stat__label">List cost (public price)</div>
                  <div className="panel-stat__value">{money(summary.total_list_cost)}</div>
                </div>
                <div className="panel-stat">
                  <div className="panel-stat__label">Savings vs list</div>
                  <div className="panel-stat__value">{money(summary.estimated_savings_vs_list)}</div>
                </div>
              </div>

              {summary.daily_trend && summary.daily_trend.length > 1 && (
                <>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <h3 style={{ margin: '4px 0' }}>Daily effective cost trend</h3>
                    <div style={{ flex: 1 }} />
                    <Tooltip content="Export trend chart as PNG" relationship="label">
                      <Button
                        appearance="subtle"
                        size="small"
                        icon={<Image24Regular />}
                        onClick={exportTrendPng}
                        data-export-ignore="true"
                      >
                        PNG
                      </Button>
                    </Tooltip>
                  </div>
                  <CostTrendChart ref={trendChartRef} data={summary.daily_trend} />
                </>
              )}

              {summary.by_service_category && summary.by_service_category.length > 0 && (
                <>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <h3 style={{ margin: '4px 0' }}>Spend by service category</h3>
                    <div style={{ flex: 1 }} />
                    <Tooltip content="Export category chart as PNG" relationship="label">
                      <Button
                        appearance="subtle"
                        size="small"
                        icon={<Image24Regular />}
                        onClick={exportCategoryPng}
                        data-export-ignore="true"
                      >
                        PNG
                      </Button>
                    </Tooltip>
                  </div>
                  <CostCategoryChart ref={categoryChartRef} data={summary.by_service_category} />
                </>
              )}

              <h3 style={{ marginBottom: 4 }}>Detailed breakdown</h3>
              <table className="panel-table">
                <thead>
                  <tr>
                    <th>Service category</th>
                    <th style={{ textAlign: 'right' }}>Effective</th>
                    <th style={{ textAlign: 'right' }}>Billed</th>
                    <th style={{ textAlign: 'right' }}>List</th>
                    <th style={{ textAlign: 'right' }}>Items</th>
                  </tr>
                </thead>
                <tbody>
                  {summary.by_service_category.map((row, i) => (
                    <tr key={`${row.category ?? 'uncategorized'}-${i}`}>
                      <td>{row.category || '(uncategorized)'}</td>
                      <td style={{ textAlign: 'right' }}>{money(row.effective)}</td>
                      <td style={{ textAlign: 'right' }}>{money(row.billed)}</td>
                      <td style={{ textAlign: 'right' }}>{money(row.list)}</td>
                      <td style={{ textAlign: 'right' }}>{row.items ?? 0}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          ) : null}
        </div>
      )}
    </div>
  );
}
