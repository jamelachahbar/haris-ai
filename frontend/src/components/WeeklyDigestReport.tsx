import { Component, memo, useMemo, useRef, type ReactNode } from 'react';
import { Button } from '@fluentui/react-components';
import { ArrowTrendingDown24Regular, ArrowTrending24Regular, Subtract24Regular, Money24Regular, DataPie24Regular, ShieldCheckmark24Regular, Warning24Regular, Search24Regular } from '@fluentui/react-icons';
import ChatBubble from './ChatBubble';
import { extractContentSegments, type UIBlock } from '../utils/uiBlockParser';
import { asRecord, DIGEST_SECTIONS, digestContent, evidenceAge, evidenceDate, evidenceState, evidenceWindow, prepareSavedReportContent, readableDigestText, weeklySpendTrend, type DigestSectionName } from '../utils/weeklyDigest';
import './WeeklyDigestReport.css';

const SECTION_KEYS: Record<DigestSectionName, string[]> = {
  Spend: ['header', 'spend', 'spend_overview'],
  Savings: ['savings', 'savings_ledger'],
  'Cost Review': ['cost', 'cost_review'],
  Rightsizing: ['rightsizing', 'vm_rightsizing'],
  Anomalies: ['cost_anomalies', 'anomalies', 'anomaly'],
};

const PRESENTATION_GROUPS = [
  { name: 'Spend', sections: ['Spend', 'Cost Review'] },
  { name: 'Savings', sections: ['Savings'] },
  { name: 'Optimization', sections: ['Rightsizing'] },
  { name: 'Anomalies', sections: ['Anomalies'] },
] as const;

class SavedContentBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed
      ? <p>A saved visualization could not be displayed. The original evidence is available in Raw evidence JSON.</p>
      : this.props.children;
  }
}

function validSavedBlock(block: UIBlock): boolean {
  const data = block.data;
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  const scalar = (value: unknown) => value == null || ['string', 'number', 'boolean'].includes(typeof value);
  const records = (value: unknown) => value === undefined || (Array.isArray(value) && value.every(item => item && typeof item === 'object' && !Array.isArray(item)));
  if (!['title', 'label', 'message', 'icon', 'value', 'labelA', 'labelB'].every(key => scalar(data[key]))) return false;
  switch (block.type) {
    case 'progress':
    case 'steps': return records(data.steps) && (data.steps === undefined || (data.steps as Record<string, unknown>[]).every(step => scalar(step.description) && scalar(step.status)));
    case 'comparison': return records(data.items) && (data.items === undefined || (data.items as Record<string, unknown>[]).every(item => scalar(item.label) && scalar(item.valueA) && scalar(item.valueB)));
    case 'data-card': return data.items === undefined || (data.items !== null && typeof data.items === 'object' && !Array.isArray(data.items) && Object.values(data.items).every(scalar));
    case 'table': return Array.isArray(data.columns) && data.columns.every(scalar) && Array.isArray(data.rows) && data.rows.every(row => Array.isArray(row) && row.every(scalar));
    case 'kpi-strip': return records(data.kpis);
    case 'cost-trend': return records(data.points);
    case 'metric':
    case 'alert': return true;
    default: return false;
  }
}

/** Both surfaces use the production chat parser, Markdown, chart and table renderer. */
const ReportContent = memo(function ReportContent({ content }: { content: string }) {
  const savedContent = useMemo(() => prepareSavedReportContent(content), [content]);
  const segments = useMemo(() => extractContentSegments(savedContent).map(segment => {
    if (segment.kind === 'text') return segment;
    if (!validSavedBlock(segment.block)) {
      return { kind: 'text' as const, text: 'A structured visualization was incomplete or unavailable in this saved response.' };
    }
    if (segment.block.type === 'table') {
      return { ...segment, block: { ...segment.block, data: {
        ...segment.block.data,
        columns: (segment.block.data.columns as unknown[]).map(value => String(value ?? '')),
        rows: (segment.block.data.rows as unknown[][]).map(row => row.map(value => String(value ?? ''))),
      } } };
    }
    return segment;
  }), [savedContent]);
  return <SavedContentBoundary key={content}><ChatBubble role="assistant" content={savedContent} segments={segments} contentOnly /></SavedContentBoundary>;
});

function sectionEvidence(details: Record<string, unknown>, name: DigestSectionName): Record<string, unknown> {
  const sections = asRecord(details.sections);
  for (const key of SECTION_KEYS[name]) {
    if (sections[key]) return asRecord(sections[key]);
  }
  if (Array.isArray(details.sections)) {
    return asRecord(details.sections.find(section => {
      const record = asRecord(section);
      return SECTION_KEYS[name].includes(String(record.id ?? record.key ?? record.name ?? ''));
    }));
  }
  return {};
}

function summaryPreview(content: string): string {
  const preview = readableDigestText(content)
    .replace(/<!--ui:[\w-]+-->[\s\S]*?<!--\/ui-->/g, ' ')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/^\s{0,3}#{1,6}\s*/gm, '')
    .replace(/[>*_`]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  const sentences = preview.match(/[^.!?]+(?:[.!?]+|$)/g) ?? [preview];
  const interpretation = sentences.map(sentence => sentence.trim())
    .filter(sentence => !/(?:\d|[$€£]|\b(?:USD|EUR|GBP|CAD|AUD)\b)/i.test(sentence))
    .join(' ');
  return interpretation.length > 220 ? `${interpretation.slice(0, 219).trimEnd()}…` : interpretation;
}

function finiteNumber(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
}

function formatAmount(value: number, currency: string): string {
  try {
    return new Intl.NumberFormat(undefined, {
      style: 'currency', currency, currencyDisplay: 'code', maximumFractionDigits: 2,
    }).format(value);
  } catch {
    return `${currency} ${new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(value)}`;
  }
}

function availableEvidence(evidence: Record<string, unknown>, unavailable: boolean): boolean {
  if (unavailable) return false;
  const status = String(evidence.status ?? '').toLowerCase();
  return evidence.available === true || ['available', 'completed', 'complete', 'success', 'succeeded'].includes(status);
}

function metricEvidenceUsable(evidence: Record<string, unknown>, unavailable: boolean): boolean {
  if (unavailable) return false;
  const status = String(evidence.status ?? '').toLowerCase();
  return !status || ['available', 'completed', 'complete', 'success', 'succeeded'].includes(status);
}

function sectionAvailability(evidence: Record<string, unknown>, state: ReturnType<typeof evidenceState>, body: string): string {
  if (state.unavailable) return state.label;
  if (availableEvidence(evidence, false)) return 'Available';
  return body ? 'Included; source status unavailable' : 'Not included';
}

export default function WeeklyDigestReport({ summary, details, generatedAt }: {
  summary: string;
  details: Record<string, unknown>;
  generatedAt?: string;
}) {
  const reportRef = useRef<HTMLDivElement>(null);
  const setSectionsOpen = (open: boolean) => {
    reportRef.current?.querySelectorAll<HTMLDetailsElement>(':scope > details:not(.weekly-digest__technical)').forEach(section => { section.open = open; });
  };
  const report = useMemo(() => digestContent(summary, details), [summary, details]);
  const sourceSections = DIGEST_SECTIONS.map(name => {
    const evidence = sectionEvidence(details, name);
    const sourceBody = report.sections[name] || (typeof evidence.rendered === 'string' ? evidence.rendered : typeof evidence.summary === 'string' ? evidence.summary : '');
    return { name, evidence, sourceBody, state: evidenceState(evidence, sourceBody) };
  });
  const sectionByName = new Map(sourceSections.map(section => [section.name, section]));
  const sourceIssues = sourceSections.filter(section => section.state.unavailable);
  const reportDate = generatedAt ?? details.generated_at;
  const preview = summaryPreview(report.summary);
  const headerEvidence = sectionEvidence(details, 'Spend');
  const headerData = asRecord(headerEvidence.data);
  const costEvidence = sectionEvidence(details, 'Cost Review');
  const costData = asRecord(costEvidence.data);
  const headerState = evidenceState(headerEvidence, report.sections.Spend);
  const costState = evidenceState(costEvidence, report.sections['Cost Review']);
  const headerSpend = finiteNumber(headerData.current_spend);
  const costSpend = finiteNumber(costData.total_cost) ?? finiteNumber(details.total_cost);
  const spendSource = metricEvidenceUsable(headerEvidence, headerState.unavailable) && headerSpend !== undefined
    ? 'header'
    : metricEvidenceUsable(costEvidence, costState.unavailable) && costSpend !== undefined ? 'cost' : undefined;
  const spend = spendSource === 'header' ? headerSpend : spendSource === 'cost' ? costSpend : undefined;
  const currency = String((spendSource === 'cost' ? costData.currency : headerData.currency) ?? costData.currency ?? headerData.currency ?? details.currency ?? '');
  const previousSpend = spendSource === 'header' ? finiteNumber(headerData.previous_spend) : undefined;
  const spendDelta = spendSource === 'header'
    ? finiteNumber(headerData.delta) ?? (spend !== undefined && previousSpend !== undefined ? spend - previousSpend : undefined)
    : undefined;
  const spendDeltaPercent = spendSource === 'header' ? finiteNumber(headerData.delta_percent) ??
    (spendDelta !== undefined && previousSpend ? (spendDelta / previousSpend) * 100 : undefined) : undefined;
  const trend = weeklySpendTrend(spend !== undefined && currency ? spendDelta : undefined);
  const TrendIcon = trend.direction === 'down' ? ArrowTrendingDown24Regular : trend.direction === 'up' ? ArrowTrending24Regular : Subtract24Regular;
  const topServices = Array.isArray(costData.top_services) ? costData.top_services
    : Array.isArray(details.top_services) ? details.top_services : [];
  const topService = asRecord(topServices[0]);
  const topServiceName = typeof topService.service === 'string' ? topService.service : typeof topService.name === 'string' ? topService.name : '';
  const topServiceCost = finiteNumber(topService.cost) ?? finiteNumber(topService.amount);
  const totalCost = finiteNumber(costData.total_cost) ?? finiteNumber(details.total_cost);
  const costCurrency = String(costData.currency ?? details.currency ?? currency);
  const concentrationAvailable = metricEvidenceUsable(costEvidence, costState.unavailable) && Boolean(topServiceName && costCurrency) && topServiceCost !== undefined && totalCost !== undefined && totalCost > 0;
  const anomalyEvidence = sectionEvidence(details, 'Anomalies');
  const anomalyData = asRecord(anomalyEvidence.data);
  const anomalyState = evidenceState(anomalyEvidence, report.sections.Anomalies);
  const anomalyArrayAvailable = availableEvidence(anomalyEvidence, anomalyState.unavailable) && Array.isArray(anomalyData.anomalies);
  const anomalyCount = anomalyArrayAvailable ? (anomalyData.anomalies as unknown[]).length : undefined;
  const lookbackDays = finiteNumber(anomalyData.lookback_days);
  const dailyPoints = finiteNumber(anomalyData.daily_points);
  const concentration = concentrationAvailable && topServiceCost !== undefined && totalCost !== undefined
    ? topServiceCost / totalCost : undefined;
  const concentrationPercent = concentration !== undefined
    ? new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 }).format(concentration) : '';
  const AnomalyIcon = anomalyCount === undefined ? Search24Regular : anomalyCount === 0 ? ShieldCheckmark24Regular : Warning24Regular;
  return (
    <div className="weekly-digest" ref={reportRef}>
      <div className="weekly-digest__kpis" role="group" aria-label="Weekly digest metrics">
        <article className={`weekly-digest__kpi weekly-digest__kpi--${trend.direction}`} aria-label="Weekly spend">
          <div className="weekly-digest__kpi-head"><span className="weekly-digest__kpi-label">Weekly spend</span><Money24Regular aria-hidden="true" /></div>
          <strong>{spend !== undefined && currency ? formatAmount(spend, currency) : headerState.unavailable ? headerState.label : 'Unavailable'}</strong>
          <span className="weekly-digest__signal"><TrendIcon aria-hidden="true" />{trend.label}</span>
          <span className="weekly-digest__kpi-detail">
            {spend !== undefined && currency && spendDelta !== undefined
              ? `${formatAmount(spendDelta, currency)}${spendDeltaPercent !== undefined ? ` (${new Intl.NumberFormat(undefined, { style: 'percent', signDisplay: 'always', maximumFractionDigits: 1 }).format(spendDeltaPercent / 100)})` : ''} week over week`
              : previousSpend !== undefined && currency ? `Previous week: ${formatAmount(previousSpend, currency)}` : 'Week-over-week change unavailable'}
          </span>
        </article>
        {concentrationAvailable && topServiceCost !== undefined && totalCost !== undefined && (
          <article className="weekly-digest__kpi weekly-digest__kpi--concentration" aria-label="Spend concentration">
            <div className="weekly-digest__kpi-head"><span className="weekly-digest__kpi-label">Spend concentration</span><DataPie24Regular aria-hidden="true" /></div>
            <strong>{topServiceName}</strong>
            {concentration !== undefined && concentration >= 0 && concentration <= 1 && (
              <div className="weekly-digest__meter" role="meter" aria-label={`${topServiceName} share of spend`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={concentration * 100} aria-valuetext={concentrationPercent}>
                <span style={{ width: `${concentration * 100}%` }} />
              </div>
            )}
            <span className="weekly-digest__kpi-detail">
              {formatAmount(topServiceCost, costCurrency)} · {concentrationPercent} of spend
            </span>
          </article>
        )}
        <article className={`weekly-digest__kpi weekly-digest__kpi--${anomalyCount === undefined ? 'missing' : anomalyCount === 0 ? 'clear' : 'watch'}`} aria-label="Anomaly scan">
          <div className="weekly-digest__kpi-head"><span className="weekly-digest__kpi-label">Anomaly scan</span><AnomalyIcon aria-hidden="true" /></div>
          <strong>{anomalyCount !== undefined ? `${anomalyCount} found` : anomalyState.unavailable ? anomalyState.label : 'Unavailable'}</strong>
          <span className="weekly-digest__signal">{anomalyCount === undefined ? 'Scan unavailable' : anomalyCount === 0 ? 'No anomalies detected' : 'Review findings'}</span>
          <span className="weekly-digest__kpi-detail">
            {anomalyArrayAvailable
              ? [lookbackDays !== undefined && `${lookbackDays}-day lookback`, dailyPoints !== undefined && `${dailyPoints} daily points`].filter(Boolean).join(' · ') || 'Evidence window not recorded'
              : anomalyState.unavailable ? anomalyState.reason : 'Anomaly evidence was not included'}
          </span>
        </article>
      </div>
      <p className="weekly-digest__narrative">{preview || 'Open the full executive summary for context.'}</p>
      <div className="weekly-digest__breakdown">
        <h3>Report breakdown</h3>
        <div>
          <Button size="small" appearance="subtle" onClick={() => setSectionsOpen(true)}>Expand report sections</Button>
          <Button size="small" appearance="subtle" onClick={() => setSectionsOpen(false)}>Collapse report sections</Button>
        </div>
      </div>
      <details className="weekly-digest__disclosure weekly-digest__summary">
        <summary>Full executive summary</summary>
        <div className="weekly-digest__summary-content">
          <ReportContent content={readableDigestText(report.summary)} />
        </div>
      </details>
      {PRESENTATION_GROUPS.map(group => {
        const sections = group.sections.map(name => sectionByName.get(name as DigestSectionName)).filter((section): section is NonNullable<typeof section> => Boolean(section));
        return (
          <details className="weekly-digest__group" key={group.name}>
            <summary>
              {group.name}
              {sections.some(section => section.state.unavailable) && <span className="weekly-digest__status">Needs review</span>}
            </summary>
            {sections.map(({ name, evidence, sourceBody, state }) => {
              const provenance = state.provenance;
              const stamp = provenance.collected_at ?? provenance.prior_success_at;
              const body = readableDigestText(sourceBody);
              const data = asRecord(evidence.data);
              const window = provenance.source_window ?? (provenance.collected_at ? undefined : provenance.prior_success_source_window) ?? data.window ?? data.source_period;
              return (
                <div className="weekly-digest__group-content" key={name}>
                  <h3>{name}</h3>
                  {state.unavailable && <p role="note">{state.reason}</p>}
                  {state.unavailable && <p>{window ? `Source window: ${evidenceWindow(window)}.` : 'Source window not recorded in this report.'}{stamp ? '' : ' Source timestamp and age not recorded; no current finding is claimed.'}</p>}
                  {state.unavailable && typeof provenance.next_attempt_at === 'string' && <p>Next collection attempt: {evidenceDate(provenance.next_attempt_at)}.</p>}
                  {typeof provenance.current_status === 'string' && <p>Latest source run: {provenance.current_status}{typeof provenance.current_updated_at === 'string' ? ` · ${evidenceDate(provenance.current_updated_at)}` : ''}.</p>}
                  {typeof provenance.collected_at === 'string' && (
                    <p>Evidence collected {evidenceDate(provenance.collected_at)} · {evidenceAge(provenance.collected_at)}{state.unavailable ? '. Not current findings.' : '.'}</p>
                  )}
                  {state.unavailable && typeof provenance.prior_success_at === 'string' && (
                    <p>Last successful evidence: {evidenceDate(provenance.prior_success_at)} · {evidenceAge(provenance.prior_success_at)}. Historical only; it does not replace the latest failed or unavailable source.</p>
                  )}
                  {body ? <ReportContent content={body} /> : !state.unavailable && (
                    <p>This saved report does not include a separate section. The original response remains available in Report details.</p>
                  )}
                </div>
              );
            })}
          </details>
        );
      })}
      <details className="weekly-digest__disclosure weekly-digest__source">
        <summary>Data availability
          <span className="weekly-digest__status">{sourceIssues.length > 0 ? `${sourceIssues.length} need review` : `${sourceSections.filter(section => availableEvidence(section.evidence, section.state.unavailable)).length} sources available`}</span>
        </summary>
        <p className="weekly-digest__availability-note">“Not recorded” means per-source provenance was not saved with this report; it does not mean the source returned no data.</p>
        <div className="weekly-digest__availability-scroll">
          <table className="weekly-digest__availability" aria-label="Source availability">
            <thead><tr><th scope="col">Source</th><th scope="col">Availability</th><th scope="col">Source window</th><th scope="col">Age</th><th scope="col">Latest run</th></tr></thead>
            <tbody>{sourceSections.map(({ name, evidence, sourceBody, state }) => {
              const provenance = state.provenance;
              const stamp = provenance.collected_at ?? provenance.prior_success_at;
              const data = asRecord(evidence.data);
              const window = provenance.source_window ?? (provenance.collected_at ? undefined : provenance.prior_success_source_window) ?? data.window ?? data.source_period;
              return <tr key={name}>
                <th scope="row">{name}</th>
                <td><strong>{name}: {sectionAvailability(evidence, state, sourceBody)}.</strong>{state.unavailable && <p>{state.reason}</p>}</td>
                <td>{window ? `Source window: ${evidenceWindow(window)}` : 'Not recorded'}</td>
                <td>{stamp ? evidenceAge(stamp) : 'Not recorded'}</td>
                <td>{typeof provenance.current_status === 'string' ? `Latest run: ${provenance.current_status}.` : 'Not recorded'}</td>
              </tr>;
            })}</tbody>
          </table>
        </div>
      </details>
      <details className="weekly-digest__disclosure weekly-digest__technical">
        <summary>Report details</summary>
        <h3>Report info</h3>
        <p className="weekly-digest__provenance">
          {report.captured ? 'Saved Haris response' : 'Legacy report'} · Generated {evidenceDate(reportDate)} · {evidenceAge(reportDate)}
        </p>
        <p className="weekly-digest__provenance">Report window: {evidenceWindow(details.evidence_window)}. Source evidence may be older.</p>
        <h3>Evidence and run details</h3>
        <p>Generated {generatedAt && Number.isFinite(Date.parse(generatedAt)) ? new Date(generatedAt).toLocaleString() : 'at an unknown time'}. Report age: {evidenceAge(generatedAt)}. Source evidence may be older.</p>
        {report.technical && <ReportContent content={report.technical} />}
        <details className="insight-details">
          <summary>Original saved response</summary>
          <ReportContent content={typeof asRecord(details.agent_response).content === 'string'
            ? String(asRecord(details.agent_response).content) : summary || 'No response saved.'} />
        </details>
        <details className="insight-details">
          <summary>Raw evidence JSON</summary>
          <pre>{JSON.stringify(details, null, 2)}</pre>
        </details>
      </details>
      <p className="weekly-digest__provenance">AI-generated content may be inaccurate. Verify important information.</p>
    </div>
  );
}
