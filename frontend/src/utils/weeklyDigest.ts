import { parseUIBlocks } from './uiBlockParser';

/** Presentation only: evidence, versions and ownership remain server-controlled. */
export const DIGEST_SECTIONS = ['Spend', 'Savings', 'Cost Review', 'Rightsizing', 'Anomalies'] as const;
export type DigestSectionName = typeof DIGEST_SECTIONS[number];

export function weeklySpendTrend(delta: unknown) {
  if (typeof delta !== 'number' || !Number.isFinite(delta)) return { direction: 'missing', label: 'Change unavailable' } as const;
  if (delta < 0) return { direction: 'down', label: 'Lower spend' } as const;
  if (delta > 0) return { direction: 'up', label: 'Higher spend' } as const;
  return { direction: 'flat', label: 'Unchanged spend' } as const;
}

export function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

export function weeklyDigestSummary(details: Record<string, unknown>) {
  const sections = asRecord(details.sections);
  const header = asRecord(sections.header ?? sections.spend ?? sections.spend_overview);
  const data = asRecord(header.data);
  const state = evidenceState(header);
  const spend = typeof data.current_spend === 'number' && Number.isFinite(data.current_spend) ? data.current_spend : null;
  const currency = typeof data.currency === 'string' ? data.currency : '';
  if (state.unavailable || spend === null || !currency || header.status !== 'available') return { amount: 'Spend unavailable', change: 'Change unavailable', direction: 'missing' } as const;
  let amount: string;
  try { amount = new Intl.NumberFormat(undefined, { style: 'currency', currency, maximumFractionDigits: 2 }).format(spend); }
  catch { amount = `${currency} ${spend.toLocaleString()}`; }
  const delta = typeof data.delta === 'number' && Number.isFinite(data.delta) ? data.delta
    : typeof data.previous_spend === 'number' && Number.isFinite(data.previous_spend) ? spend - data.previous_spend : undefined;
  const percent = typeof data.delta_percent === 'number' && Number.isFinite(data.delta_percent) ? data.delta_percent
    : delta !== undefined && typeof data.previous_spend === 'number' && data.previous_spend !== 0 ? delta / data.previous_spend * 100 : undefined;
  const trend = weeklySpendTrend(delta);
  return { amount, change: `${trend.label}${percent !== undefined ? ` (${new Intl.NumberFormat(undefined, { signDisplay: 'always', maximumFractionDigits: 1 }).format(percent)}%)` : ''}`, direction: trend.direction };
}

export function weeklyDigestHeadline(details: Record<string, unknown>): string {
  const summary = weeklyDigestSummary(details);
  return `${summary.amount} · ${summary.change}`;
}

function sectionName(heading: string): DigestSectionName | 'summary' | 'technical' | null {
  const name = heading.toLowerCase().replace(/[*_`]/g, '').replace(/^\d+[.)]\s*/, '').replace(/[:#]\s*$/, '').trim();
  if (/^(executive summary|summary|overview)$/.test(name)) return 'summary';
  if (/^(spend|spend overview|week.over.week spend|weekly spend)(\s|$)/.test(name)) return 'Spend';
  if (/^(savings|savings ledger)(\s|$)/.test(name)) return 'Savings';
  if (/^cost review(\s|$)/.test(name)) return 'Cost Review';
  if (/^(rightsizing|vm rightsizing)(\s|$)/.test(name)) return 'Rightsizing';
  if (/^(anomalies|anomaly|cost anomalies|past.week anomalies)(\s|$)/.test(name)) return 'Anomalies';
  if (/^(evidence|technical|run details|diagnostics|sources)(\s|$)/.test(name)) return 'technical';
  return null;
}

/** Split only report headings, never headings inside fenced code or UI payloads. */
export function splitDigestContent(content: string) {
  const parts: Record<string, string[]> = { summary: [], technical: [] };
  let active = 'summary';
  let fence: string | null = null;
  let inUi = false;
  let sectionDepth = 6;
  for (const line of content.split('\n')) {
    const marker = /^\s{0,3}(`{3,}|~{3,})/.exec(line)?.[1];
    if (marker && !inUi) {
      if (!fence) fence = marker;
      else if (marker[0] === fence[0] && marker.length >= fence.length) fence = null;
      (parts[active] ??= []).push(line);
      continue;
    }
    const heading = !fence && !inUi
      ? /^(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line) : null;
    const boldHeading = !fence && !inUi ? /^\s*\*\*(.+?)\*\*:?\s*$/.exec(line) : null;
    const title = heading?.[2] ?? boldHeading?.[1];
    const name = title ? sectionName(title) : null;
    if (name) {
      active = name;
      sectionDepth = heading?.[1].length ?? 2;
      parts[active] ??= [];
      continue;
    }
    // Preserve additional report sections, but do not expose technical appendices
    // merely because they have an unfamiliar heading.
    if (heading && heading[1].length <= sectionDepth && active !== 'summary') active = 'technical';
    (parts[active] ??= []).push(line);
    if (!fence && /<!--ui:[\w-]+-->/.test(line)) inUi = true;
    if (/<!--\/ui-->/.test(line)) inUi = false;
  }
  return {
    summary: parts.summary.join('\n').trim(),
    sections: Object.fromEntries(DIGEST_SECTIONS.map(name => [name, (parts[name] ?? []).join('\n').trim()])) as Record<DigestSectionName, string>,
    technical: parts.technical.join('\n').trim(),
  };
}

export function digestContent(summary: string, details: Record<string, unknown>) {
  const response = asRecord(details.agent_response);
  const captured = typeof response.content === 'string' && response.content.trim() ? response.content : null;
  const split = splitDigestContent(captured ?? summary);
  // If the capture omits an executive-summary heading, retain the persisted
  // summary rather than manufacture one from evidence or hide the whole report.
  return { ...split, summary: split.summary || splitDigestContent(summary).summary || 'No executive summary provided.', captured: Boolean(captured) };
}

export function evidenceAge(value: unknown, now = Date.now()): string {
  if (typeof value !== 'string' || !value) return 'Timestamp unavailable';
  const timestamp = Date.parse(value);
  if (!Number.isFinite(timestamp)) return 'Timestamp unavailable';
  if (timestamp > now + 300_000) return 'Timestamp is in the future';
  const age = Math.max(0, now - timestamp);
  const days = Math.floor(age / 86_400_000);
  const hours = Math.floor(age / 3_600_000);
  const minutes = Math.floor(age / 60_000);
  return days ? `${days} day${days === 1 ? '' : 's'} old`
    : hours ? `${hours} hour${hours === 1 ? '' : 's'} old`
    : minutes ? `${minutes} minute${minutes === 1 ? '' : 's'} old` : 'Less than a minute old';
}

export function evidenceDate(value: unknown): string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value))
    ? new Date(value).toLocaleString() : 'Timestamp unavailable';
}

/** Local date-time; unparseable values are shown verbatim. */
export function formatDate(value?: string, fallback = 'Date unavailable'): string {
  if (!value) return fallback;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

/** Do not expose correlation IDs or opaque exceptions as the primary error. */
export function digestFailure(message?: string): string {
  if (/invalid_synthesis_output/.test(message ?? '')) return 'Haris produced a report that failed validation. Retry to generate a new one.';
  if (/429|throttl|rate.limit/i.test(message ?? '')) return 'Azure cost data is temporarily rate-limited. Retry after the service has recovered.';
  if (/401|403|permission|authoriz|credential/i.test(message ?? '')) return 'The digest could not read a required source. Check access with your administrator before retrying.';
  if (/cost_query_failed|cost_collection_failed|collector_failed/.test(message ?? '')) return 'Current cost collection could not complete. The previous report remains available; retry to collect current data.';
  if (/upstream_query_failed/.test(message ?? '')) return 'A required source query could not complete. Retry when cost collection is available.';
  return 'The latest digest attempt could not finish. Retry to generate a current report.';
}

export function evidenceReason(reason: unknown): string {
  const value = typeof reason === 'string' || typeof reason === 'number' ? String(reason) : '';
  if (/429|throttl|rate.limit/i.test(value)) return 'Azure cost data is temporarily rate-limited. Retry after the service has recovered.';
  if (/401|403|permission|authoriz|credential/i.test(value)) return 'A required source could not be read. Check access with your administrator.';
  if (value.includes('savings_summary_incomplete')) return 'Savings totals were withheld because the ledger summary is incomplete. This is not a zero result; review the ledger coverage before using the figure.';
  if (value.includes('action_owner_not_configured')) return 'The Savings source owner is not configured for this digest. Missing savings are not zero savings.';
  if (value.includes('subscription_scope_required')) return 'Rightsizing recommendations require a subscription scope. No candidates were evaluated for this report.';
  if (value.includes('advisor_denied')) return 'Azure Advisor access was denied for rightsizing recommendations. Check the digest identity and scope permissions.';
  if (/upstream_query_failed|anomaly_analysis_unavailable/.test(value)) return 'Anomaly analysis could not complete because its source query was unavailable. Current cost evidence is required; missing anomalies are not a clean result.';
  if (/cost_query_failed|cost_collection_failed|collector_failed/.test(value)) return 'Current cost collection could not complete. Spend and dependent analysis are unavailable, not zero. Generate an updated report to retry.';
  if (/stale/i.test(value)) return 'Source evidence is too old to use as a current finding. Generate an updated report to collect fresh evidence.';
  if (value.includes('owner_ledger_unavailable')) return 'The savings ledger for this report’s account was unavailable. Missing savings are not zero savings.';
  if (value.includes('anomaly_cost_input_not_current')) return 'Anomaly findings do not have current cost evidence. Historical results are not current findings.';
  if (/window/i.test(value)) return 'The required evidence window was unavailable. Generate an updated report to try again.';
  return 'Current source evidence was unavailable. It is not a zero result. Generate an updated report to try again.';
}

export function evidenceState(section: Record<string, unknown>, savedText = '') {
  const provenance = {
    ...asRecord(asRecord(section.data).input_provenance),
    ...asRecord(section.input_provenance),
    ...asRecord(section.provenance),
  };
  const failure = asRecord(provenance.current_failure);
  const upstreamFailure = asRecord(asRecord(provenance.cost_input).current_failure);
  const legacyReason = /unavailable:\s*([a-z][\w-]*)/i.exec(savedText)?.[1];
  const reasonCode = section.reason ?? legacyReason;
  const stale = section.status === 'stale' || reasonCode === 'input_stale';
  const hasFailure = Object.keys(failure).length > 0 || typeof provenance.current_failure === 'string';
  const failed = provenance.current_status === 'failed' || hasFailure ||
    (typeof reasonCode === 'string' && /query_failed|collection_failed|collector_failed|rate_limited/.test(reasonCode));
  const unavailable = stale || failed || section.status === 'unavailable' || section.available === false || Boolean(legacyReason);
  const label = stale ? 'Stale evidence' : failed ? 'Source failed for this report' : unavailable ? 'Unavailable' : '';
  // A generic query code must not mask a recorded HTTP 429. Look at the
  // collector and dependent-input metadata together, without guessing auth.
  const recordedReasons = [
    reasonCode, failure.code, failure.message, failure.status_code,
    typeof provenance.current_failure === 'string' ? provenance.current_failure : '',
    upstreamFailure.code, upstreamFailure.message, upstreamFailure.status_code,
  ].filter(value => (typeof value === 'string' && value) || typeof value === 'number').join(' ');
  const reason = evidenceReason(recordedReasons);
  return { provenance, stale, failed, unavailable, label, reason };
}

export function evidenceWindow(value: unknown): string {
  const window = asRecord(value);
  const start = window.start ?? window.start_date;
  const end = window.end ?? window.end_date;
  const day = (date: unknown) => typeof date === 'string' && Number.isFinite(Date.parse(date))
    ? (/^\d{4}-\d{2}-\d{2}$/.test(date) ? date : evidenceDate(date)) : null;
  const from = day(start);
  const to = day(end);
  return from && to ? `${from} to ${to}` : 'Source window unavailable';
}

/** Reader-friendly copy only; the original persisted response is untouched. */
export function readableDigestText(content: string): string {
  return content
    .replace(/^.*Evidence collected at.*$/gm, '')
    .replace(/(?:unavailable:\s*)?`?(cost_rate_limited|cost_query_failed|upstream_query_failed|anomaly_analysis_unavailable|cost_collection_failed|collector_failed|input_stale|anomaly_cost_input_not_current|owner_ledger_unavailable)`?/g,
      (_, code: string) => evidenceReason(code))
    .replace(/\bunavailable:([a-z][\w-]*)/g, (_, code: string) => evidenceReason(code))
    .trim();
}

/** The live parser retains undecodable closed blocks as text for streaming.
 * Saved reports must show a fallback instead, without duplicating its tolerant
 * JSON decoder or changing valid block parsing.
 */
export function prepareSavedReportContent(content: string): string {
  return content.replace(/<!--ui:(\w[\w-]*)-->[\s\S]*?<!--\/ui-->/g, markedBlock =>
    parseUIBlocks(markedBlock).blocks.length > 0 ? markedBlock
      : '\n\nA structured visualization was incomplete or unavailable in this saved response.\n\n');
}
