import { describe, expect, it } from 'vitest';
import { digestContent, digestFailure, evidenceAge, evidenceDate, evidenceReason, evidenceState, evidenceWindow, prepareSavedReportContent, readableDigestText, splitDigestContent, weeklySpendTrend, weeklyDigestHeadline, weeklyDigestSummary } from './weeklyDigest';

describe('saved digest presentation', () => {
  it('exposes separate summary fields without manufacturing unavailable spend', () => {
    expect(weeklyDigestSummary({})).toEqual({ amount: 'Spend unavailable', change: 'Change unavailable', direction: 'missing' });
    const details = { sections: { header: { status: 'available', data: { current_spend: 120, previous_spend: 100, currency: 'USD' } } } };
    const summary = weeklyDigestSummary(details);
    expect(summary.direction).toBe('up');
    expect(summary.change).toBe('Higher spend (+20%)');
    expect(weeklyDigestHeadline(details)).toBe(`${summary.amount} · ${summary.change}`);
  });
  it('formats persisted spend and signed change, including zero, without treating failed evidence as current', () => {
    const details = { sections: { header: { status: 'available', data: { current_spend: 0, previous_spend: 100, currency: 'USD' } } } };
    expect(weeklyDigestHeadline(details)).toContain('Lower spend (-100%)');
    expect(weeklyDigestHeadline({})).toBe('Spend unavailable · Change unavailable');
    expect(weeklyDigestHeadline({ sections: { header: { ...details.sections.header, provenance: { current_status: 'failed' } } } })).toBe('Spend unavailable · Change unavailable');
  });
  it.each([
    [-249.01, 'down', 'Lower spend'], [249.01, 'up', 'Higher spend'],
    [0, 'flat', 'Unchanged spend'], [null, 'missing', 'Change unavailable'],
    [undefined, 'missing', 'Change unavailable'], [NaN, 'missing', 'Change unavailable'],
    [Infinity, 'missing', 'Change unavailable'], ['-20', 'missing', 'Change unavailable'],
  ])('classifies cost change %s without coercing missing evidence', (delta, direction, label) => {
    expect(weeklySpendTrend(delta)).toEqual({ direction, label });
  });

  it('prefers actual captured content over legacy summary and separates all five sections', () => {
    const content = '## Executive summary\nCaptured summary.\n## Spend\nSpend details.\n## Savings\nSavings details.\n## Cost Review\nReview.\n## Rightsizing\nVMs.\n## Anomalies\nSignals.\n## Evidence\nRun details.';
    const report = digestContent('Old summary', { agent_response: { content } });
    expect(report.summary).toBe('Captured summary.');
    expect(report.sections).toEqual({
      Spend: 'Spend details.', Savings: 'Savings details.', 'Cost Review': 'Review.',
      Rightsizing: 'VMs.', Anomalies: 'Signals.',
    });
    expect(report.technical).toBe('Run details.');
    expect(report.captured).toBe(true);
  });

  it('preserves old records and malformed or blank capture fallback', () => {
    for (const agent_response of [undefined, null, { content: 42 }, { content: ' ' }, []]) {
      const report = digestContent('Legacy narrative.\n## Week-over-week spend\nPast spend.', { agent_response });
      expect(report.summary).toBe('Legacy narrative.');
      expect(report.sections.Spend).toBe('Past spend.');
      expect(report.captured).toBe(false);
    }
  });

  it('does not split code fences, structured payloads, or subordinate headings', () => {
    const report = splitDigestContent('## Spend\n```md\n## Savings\nliteral\n```\n<!--ui:alert-->\n{"message":"## Anomalies"}\n<!--/ui-->\n### Drivers\nDriver detail.\n## Savings\nSaved.');
    expect(report.sections.Spend).toContain('## Savings\nliteral');
    expect(report.sections.Spend).toContain('### Drivers');
    expect(report.sections.Savings).toBe('Saved.');
    expect(report.sections.Anomalies).toBe('');
  });

  it('retains unfamiliar appendix and headingless captured output without inventing findings', () => {
    expect(splitDigestContent('## Spend\nCost.\n## Appendix\nExtra.').technical).toContain('Extra.');
    const report = digestContent('Legacy', { agent_response: { content: 'Plain live response.' } });
    expect(report.summary).toBe('Plain live response.');
    expect(Object.values(report.sections).every(value => value === '')).toBe(true);
  });

  it('reports age with explicit unknown timestamps instead of false freshness', () => {
    const now = Date.parse('2026-10-04T10:00:00Z');
    expect(evidenceAge('2026-10-01T10:00:00Z', now)).toBe('3 days old');
    expect(evidenceAge('2026-10-04T08:00:00Z', now)).toBe('2 hours old');
    expect(evidenceAge('not-a-date', now)).toBe('Timestamp unavailable');
    expect(evidenceAge(undefined, now)).toBe('Timestamp unavailable');
    expect(evidenceAge('2026-10-05T08:00:00Z', now)).toBe('Timestamp is in the future');
    expect(evidenceDate('invalid')).toBe('Timestamp unavailable');
  });

  it('maps the existing section provenance without treating prior success as current success', () => {
    const state = evidenceState({ status: 'unavailable', provenance: {
      current_status: 'failed', current_failure: { code: '429' }, prior_success_at: '2026-10-01',
    } });
    expect(state.failed).toBe(true);
    expect(state.label).toBe('Source failed for this report');
    expect(state.reason).toContain('rate-limited');
    expect(state.provenance.prior_success_at).toBe('2026-10-01');
  });

  it('reads synthesis input provenance when direct section provenance is absent', () => {
    const state = evidenceState({ status: 'unavailable', reason: 'subscription_scope_required', input_provenance: {
      current_status: 'failed', current_failure: { code: 'subscription_scope_required' },
      prior_success_at: '2026-10-11T09:00:00Z',
    } });
    expect(state.provenance.current_status).toBe('failed');
    expect(state.reason).toContain('subscription scope');
    expect(evidenceReason('savings_summary_incomplete')).toContain('totals were withheld');
  });

  it('keeps opaque run errors out of primary copy with actionable failure guidance', () => {
    expect(digestFailure('HTTP 429 correlation secret-looking-id')).toContain('rate-limited');
    expect(digestFailure('403')).toContain('administrator');
    expect(digestFailure('opaque_internal_stack')).not.toContain('opaque_internal_stack');
  });

  it('explains invalid synthesis output without exposing the code and leaves other codes unchanged', () => {
    const message = digestFailure('invalid_synthesis_output Synthesis failed schema check');
    expect(message).toBe('Haris produced a report that failed validation. Retry to generate a new one.');
    expect(message).not.toContain('invalid_synthesis_output');
    expect(digestFailure('cost_query_failed')).toContain('cost collection');
    expect(digestFailure('opaque')).toBe('The latest digest attempt could not finish. Retry to generate a current report.');
  });

  it('maps known rate limits and legacy cost-query failures without claiming authentication failure', () => {
    expect(evidenceReason('cost_rate_limited')).toContain('rate-limited');
    expect(evidenceReason(429)).toContain('rate-limited');
    expect(evidenceReason('cost_query_failed')).toContain('cost collection');
    expect(evidenceReason('upstream_query_failed')).toContain('source query');
    for (const code of ['cost_query_failed', 'upstream_query_failed', 'cost_rate_limited']) {
      expect(evidenceReason(code)).not.toMatch(/administrator|access|authoriz|credential/);
      expect(readableDigestText(`unavailable:${code}`)).not.toContain(code);
    }
    expect(digestFailure('cost_query_failed')).toContain('cost collection');
  });

  it('keeps recorded 429 visible even when generic failure code or upstream metadata precedes it', () => {
    expect(evidenceState({ status: 'unavailable', provenance: {
      current_status: 'failed', current_failure: { code: 'cost_query_failed', message: 'HTTP 429' },
    } }).reason).toContain('rate-limited');
    expect(evidenceState({ status: 'unavailable', reason: 'anomaly_cost_input_not_current', provenance: {
      cost_input: { current_failure: { code: 'cost_rate_limited' } },
    } }).reason).toContain('rate-limited');
  });

  it('supports failure-only legacy markdown and formats source windows without inventing missing ones', () => {
    const state = evidenceState({}, 'unavailable:cost_query_failed');
    expect(state.unavailable).toBe(true);
    expect(state.reason).toContain('cost collection');
    expect(evidenceWindow({ start: '2026-09-01', end: '2026-10-01' })).toBe('2026-09-01 to 2026-10-01');
    expect(evidenceWindow({ start: 'not a date', end: '2026-10-01' })).toBe('Source window unavailable');
    expect(evidenceWindow(null)).toBe('Source window unavailable');
    const display = readableDigestText('Legacy summary.\n## Cost Review\nunavailable:cost_query_failed\n## Anomalies\nunavailable:upstream_query_failed');
    expect(display).toContain('Legacy summary.');
    expect(display).not.toContain('unavailable:');
  });

  it('preprocesses only undecodable closed UI payloads and leaves tolerant shared parsing unchanged', () => {
    const valid = '<!--ui:metric-->{"label":"Spend","value":NaN}<!--/ui-->';
    const malformed = '<!--ui:metric-->{"raw_payload": broken}<!--/ui-->';
    const partial = '<!--ui:metric-->{"value":';
    const output = prepareSavedReportContent(`Before\n${malformed}\nBetween\n${valid}\nAfter`);
    expect(output).not.toContain('raw_payload');
    expect(output).toContain('incomplete or unavailable');
    expect(output).toContain(valid);
    expect(output).toContain('Before');
    expect(output).toContain('Between');
    expect(output).toContain('After');
    expect(prepareSavedReportContent(partial)).toBe(partial);
  });
});
