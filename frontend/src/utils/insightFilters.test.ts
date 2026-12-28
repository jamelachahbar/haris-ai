import { describe, expect, it } from 'vitest';
import type { Insight } from '../api/harnessApi';
import { applyInsightFilters, DEFAULT_INSIGHT_FILTERS, latestVersions } from './insightFilters';

function insight(id: string, overrides: Partial<Insight> = {}): Insight {
  return {
    id, title: 'Weekly FinOps digest', summary: '', job_name: 'weekly-digest',
    created_at: '2026-10-04T12:00:00Z', details: {}, raw: {}, ...overrides,
  };
}

describe('latestVersions', () => {
  it('keeps the highest version when an older version is listed first', () => {
    const items = [
      insight('w40-v1', { details: { report_period: '2026-W40', report_version: 1 }, created_at: '2026-10-05T12:00:00Z' }),
      insight('w40-v3', { details: { report_period: '2026-W40', report_version: 3 }, created_at: '2026-10-03T12:00:00Z' }),
      insight('w40-v2', { details: { report_period: '2026-W40', report_version: 2 } }),
    ];
    expect(latestVersions(items).map(item => item.id)).toEqual(['w40-v3']);
    expect(applyInsightFilters(items, DEFAULT_INSIGHT_FILTERS).hiddenOlder).toBe(2);
  });

  it('never hides non-digest insights, even when they carry report_version', () => {
    const items = [
      insight('scan-1', { job_name: 'daily-anomaly-scan', title: 'Spike', details: { report_period: 'P', report_version: 1 } }),
      insight('scan-2', { job_name: 'daily-anomaly-scan', title: 'Spike', details: { report_period: 'P', report_version: 2 } }),
      insight('adhoc', { job_name: undefined, details: { report_version: 5 } }),
    ];
    expect(latestVersions(items).map(item => item.id)).toEqual(['scan-1', 'scan-2', 'adhoc']);
  });

  it('keeps legacy digests that share a title but have no period', () => {
    const items = [insight('legacy-a'), insight('legacy-b')];
    expect(latestVersions(items).map(item => item.id)).toEqual(['legacy-a', 'legacy-b']);
  });
});
