import type { Insight, InsightChatPrefill } from '../api/harnessApi';
import { asRecord, digestContent } from './weeklyDigest';

export interface InsightFilters {
  text: string;
  jobs: string[];
  severities: string[];
  latestOnly: boolean;
}

export const DEFAULT_INSIGHT_FILTERS: InsightFilters = { text: '', jobs: [], severities: [], latestOnly: true };

export function hasActiveFilters(filters: InsightFilters): boolean {
  return filters.text.trim() !== '' || filters.jobs.length > 0 || filters.severities.length > 0 || !filters.latestOnly;
}

export function insightKey(insight: Insight): string {
  return insight.id || insight.title;
}

export function reportVersion(insight: Insight): number {
  return typeof insight.details.report_version === 'number' ? insight.details.report_version : 1;
}

export function digestDiscussion(insight: Insight): InsightChatPrefill {
  return {
    prompt: `Discuss my saved weekly digest "${insight.title}" (version ${reportVersion(insight)}). What changed and what should I prioritize?`,
    insightId: insight.id,
    reportVersion: reportVersion(insight),
  };
}

function isVersionedReport(insight: Insight): boolean {
  return insight.job_name === 'weekly-digest';
}

function reportGroup(insight: Insight): string {
  const { report_period, period } = insight.details;
  const span = typeof report_period === 'string' && report_period ? `period:${report_period}`
    : typeof period === 'string' && period ? `period:${period}` : `id:${insight.id}`;
  return `${insight.job_name ?? ''}::${span}`;
}

function newer(a: Insight, b: Insight): boolean {
  const byVersion = reportVersion(a) - reportVersion(b);
  if (byVersion !== 0) return byVersion > 0;
  return (Date.parse(a.created_at ?? '') || 0) > (Date.parse(b.created_at ?? '') || 0);
}

/** Keeps the newest version of each weekly digest period; other insights are always kept. */
export function latestVersions(items: Insight[]): Insight[] {
  const best = new Map<string, Insight>();
  for (const item of items) {
    if (!isVersionedReport(item)) continue;
    const key = reportGroup(item);
    const current = best.get(key);
    if (!current || newer(item, current)) best.set(key, item);
  }
  return items.filter(item => !isVersionedReport(item) || best.get(reportGroup(item)) === item);
}

/** Lower-cased searchable text, including executive summary and section content of saved reports. */
export function insightSearchText(insight: Insight): string {
  const parts: unknown[] = [insight.title, insight.summary, insight.job_name, insight.severity];
  if (insight.job_name === 'weekly-digest') {
    const report = digestContent(insight.summary, insight.details);
    parts.push(report.summary, ...Object.values(report.sections));
  }
  for (const section of Object.values(asRecord(insight.details.sections))) {
    const record = asRecord(section);
    parts.push(record.rendered, record.summary);
  }
  return parts.filter((value): value is string => typeof value === 'string' && value !== '').join('\n').toLowerCase();
}

export function distinctValues(items: Insight[], field: 'job_name' | 'severity'): string[] {
  const values = new Set<string>();
  for (const item of items) {
    const value = item[field];
    if (value) values.add(field === 'severity' ? value.toLowerCase() : value);
  }
  return [...values].sort();
}

export function applyInsightFilters(
  items: Insight[],
  filters: InsightFilters,
  searchText: (insight: Insight) => string = insightSearchText,
): { shown: Insight[]; hiddenOlder: number; total: number } {
  const pool = filters.latestOnly ? latestVersions(items) : items;
  const term = filters.text.trim().toLowerCase();
  const shown = pool.filter(item =>
    (filters.jobs.length === 0 || (item.job_name !== undefined && filters.jobs.includes(item.job_name))) &&
    (filters.severities.length === 0 || (item.severity !== undefined && filters.severities.includes(item.severity.toLowerCase()))) &&
    (!term || searchText(item).includes(term)));
  return { shown, hiddenOlder: items.length - pool.length, total: items.length };
}
