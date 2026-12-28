import { createElement } from 'react';
import { JSDOM } from 'jsdom';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import WeeklyDigestReport from './WeeklyDigestReport';
import ChatBubble from './ChatBubble';
import backendReport from './weeklyDigest.backend.fixture.json';

vi.mock('../contexts/ThemeContext', () => ({ useTheme: () => ({ isDark: false }) }));
vi.mock('../config/env', () => ({ default: { BACKEND_URL: '' }, loadRuntimeConfig: vi.fn() }));

const content = '## Executive summary\nVisible summary.\n## Spend\n<!--ui:metric-->{"label":"Spend","value":"123 USD"}<!--/ui-->\n## Savings\n| State | Amount |\n| --- | --- |\n| Verified | 10 USD |\n## Cost Review\nReview detail.\n## Rightsizing\nNo recommendation.\n## Anomalies\nNo detected window.\n## Evidence\nSource window.';

const reportInfo = (html: string) => {
  const start = html.indexOf('<h3>Report info</h3>');
  return html.slice(start, html.indexOf('<h3>Evidence and run details</h3>', start));
};

describe('weekly digest renderer', () => {
  const kpis = (header: Record<string, unknown>, cost: Record<string, unknown> = {}) => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Weekly overview.', details: { sections: {
        header: { status: 'available', data: { current_spend: 989.69, currency: 'USD', ...header } },
        cost: { status: 'available', data: cost },
        cost_anomalies: { status: 'available', data: { anomalies: [], lookback_days: 45 } },
      } },
    }));
    return html.slice(0, html.indexOf('<p class="weekly-digest__narrative">'));
  };

  it.each([
    [-249.01, -20.1, 'down', 'Lower spend', '-20.1%'],
    [249.01, 20.1, 'up', 'Higher spend', '+20.1%'],
    [0, 0, 'flat', 'Unchanged spend', '0%'],
    [null, null, 'missing', 'Change unavailable', 'Week-over-week change unavailable'],
  ])('renders spend direction and non-color wording for %s', (delta, delta_percent, direction, label, detail) => {
    const html = kpis({ delta, delta_percent });
    expect(html).toContain(`weekly-digest__kpi--${direction}`);
    expect(html).toContain(label);
    expect(html).toContain(typeof delta_percent === 'number'
      ? new Intl.NumberFormat(undefined, { style: 'percent', signDisplay: 'always', maximumFractionDigits: 1 }).format(delta_percent / 100)
      : detail);
    expect(html).toContain('aria-hidden="true"');
    expect(html).toContain('role="group" aria-label="Weekly digest metrics"');
    expect(html).not.toMatch(/savings|saved/i);
  });

  it('keeps unknown percentages absent and derives change only from actual previous spend', () => {
    expect(kpis({ delta: -10 })).not.toContain('%');
    expect(kpis({ previous_spend: 1238.7 })).toContain('Lower spend');
    expect(kpis({ previous_spend: 0, delta: 989.69 })).not.toContain('%');
    expect(kpis({ current_spend: null, delta: -249.01, delta_percent: -20.1 })).toContain('Change unavailable');
    expect(kpis({ current_spend: null, delta: -249.01, delta_percent: -20.1 }, { total_cost: 989.69, currency: 'USD' })).not.toContain('Lower spend');
  });

  it('renders a labelled actual concentration meter, long service names and evidence-backed clean scan', () => {
    const service = 'API Management with a very long service and subscription description';
    const html = kpis({ delta: -249.01, delta_percent: -20.1 }, {
      total_cost: 989.69, currency: 'USD', top_services: [{ service, cost: 548.95 }],
    });
    expect(html).toContain(service);
    const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 }).format(548.95 / 989.69);
    expect(html).toContain(`${percent} of spend`);
    expect(html).toContain(`aria-label="${service} share of spend"`);
    expect(html).toContain('role="meter"');
    expect(html).toContain(`aria-valuetext="${percent}"`);
    expect(html).toContain('weekly-digest__kpi--clear');
    expect(html).toContain('No anomalies detected');
    expect(html).not.toContain('recharts');
  });

  it('renders actual backend-dispatched evidence and captured response with aligned provenance', () => {
    const details = backendReport.details;
    expect(details.agent_response.content).toBe(details.synthesis.final_response);
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: backendReport.summary, details, generatedAt: backendReport.created_at,
    }));
    expect(html).toContain('Saved Haris response');
    expect(html).toContain('700.00 USD');
    for (const title of ['Spend', 'Savings', 'Optimization', 'Anomalies']) expect(html).toContain(`<summary>${title}`);
    expect(html.match(/class="weekly-digest__group"/g)).toHaveLength(4);
    expect(html).toContain('<h3>Cost Review</h3>');
    expect(html).toContain('<summary>Report details</summary>');
    expect(html).toContain('<summary>Data availability');
    expect(html).toContain('Not recorded” means per-source provenance was not saved');
    expect(html).toContain('700.00');
    expect(html).toContain('Compute');
    expect(html).toContain('100% of spend');
    expect(html).toContain('0 found');
    expect(html).toContain('45-day lookback');
    const narrativeStart = html.indexOf('<p class="weekly-digest__narrative">');
    const narrative = html.slice(narrativeStart, html.indexOf('</p>', narrativeStart));
    expect(narrative).not.toContain('700');
    expect(narrative.length).toBeLessThan(260);
    expect(html).not.toMatch(/<details[^>]*\sopen(?:[=\s>])/);
    for (const source of [
      details.sections.header, details.sections.cost,
      details.sections.vm_rightsizing, details.sections.cost_anomalies,
    ]) {
      expect(source.provenance.current_status).toBe('completed');
      expect(source.provenance.collected_at).toBeTruthy();
      expect(source.provenance.source_window.start).toBeTruthy();
      expect(source.provenance.current_failure).toBeNull();
    }
    const failedDetails = {
      ...details,
      sections: {
        ...details.sections,
        cost: {
          ...details.sections.cost, status: 'stale', reason: 'input_stale',
          provenance: {
            ...details.sections.cost.provenance, current_status: 'failed',
            current_failure: { code: 'cost_query_failed' },
          },
        },
      },
    };
    const failedHtml = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: backendReport.summary, details: failedDetails,
    }));
    expect(failedHtml).not.toContain('Source status');
    expect(failedHtml).toContain('Stale evidence');
    expect(failedHtml).toContain('Not current findings');
    expect(failedHtml).toContain('Source window:');
  });

  it('uses saved input provenance and source periods in data availability', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: '## Executive summary\nPartial report.',
      details: { sections: {
        savings: { status: 'unavailable', reason: 'action_owner_not_configured', input_provenance: {
          current_status: 'failed', current_updated_at: '2026-10-12T09:00:00Z', current_failure: { code: 'action_owner_not_configured' },
          prior_success_at: '2026-10-11T09:00:00Z', prior_success_source_window: { start: '2026-10-05', end: '2026-10-12' },
        } },
        cost: { status: 'available', data: { source_period: { start: '2026-10-05', end: '2026-10-12' } } },
      } },
    }));
    const document = new JSDOM(html).window.document;
    const rows = [...document.querySelectorAll('.weekly-digest__availability tbody tr')];
    const savings = rows.find(row => row.querySelector('th')?.textContent === 'Savings');
    const cost = rows.find(row => row.querySelector('th')?.textContent === 'Cost Review');
    expect(savings?.textContent).toContain('Source window: 2026-10-05 to 2026-10-12');
    expect(savings?.textContent).toContain('Latest run: failed');
    expect(savings?.textContent).toContain('not configured for this digest');
    expect(cost?.textContent).toContain('Source window: 2026-10-05 to 2026-10-12');
  });

  it('shows a concise executive summary preview and keeps native section and evidence disclosures collapsed', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Legacy text', details: { agent_response: { content }, report_version: 2 },
      generatedAt: '2026-10-04T10:00:00Z',
    }));
    expect(html).toContain('Visible summary.');
    expect(html).toContain('<summary>Full executive summary</summary>');
    expect(html).toContain('<summary>Report details</summary>');
    for (const title of ['Spend', 'Savings', 'Optimization', 'Anomalies']) {
      expect(html).toContain(`<summary>${title}`);
    }
    expect(html).toContain('<h3>Cost Review</h3>');
    expect(html).not.toMatch(/<details[^>]*\sopen(?:[=\s>])/);
    expect(html).toContain('weekly-digest__narrative');
    expect(html).toContain('gen-ui-metric');
    expect(html).toContain('gen-ui-table');
    expect(html).toContain('Saved Haris response');
    expect(html).not.toContain('Copy message');
    expect(html).not.toContain('Helpful');
  });

  it('keeps the full executive summary and source issue evidence inside collapsed disclosures', () => {
    const fullSummary = `Recorded spend remains positive. ${'Additional detail remains available in the expanded report. '.repeat(5)}`;
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: fullSummary,
      details: { sections: { cost: { status: 'unavailable', reason: 'cost_query_failed' } } },
    }));
    const executive = html.slice(html.indexOf('<details class="weekly-digest__disclosure weekly-digest__summary">'), html.indexOf('</details>'));
    expect(executive).toContain('<summary>Full executive summary</summary>');
    expect(executive).toContain(fullSummary.trimEnd());
    const narrativeStart = html.indexOf('<p class="weekly-digest__narrative">');
    const preview = html.slice(narrativeStart, html.indexOf('</p>', narrativeStart));
    expect(preview).toContain('…');
    expect(preview.length).toBeLessThan(260);

    const issueStart = html.indexOf('<details class="weekly-digest__disclosure weekly-digest__source">');
    const issueEnd = html.indexOf('</details>', issueStart);
    const issueDisclosure = html.slice(issueStart, issueEnd);
    expect(issueDisclosure).not.toMatch(/^<details[^>]*\sopen(?:[=\s>])/);
    expect(issueDisclosure).toContain('Data availability');
    expect(issueDisclosure).toContain('1 need review');
    expect(issueDisclosure).toContain('<table class="weekly-digest__availability"');
    expect(issueDisclosure).toContain('Cost Review: Source failed for this report.');
    expect(issueDisclosure).toContain('Current cost collection could not complete');
    expect(reportInfo(html)).not.toContain('source issue');
    expect(html).not.toMatch(/<details[^>]*\sopen(?:[=\s>])/);
    expect(html).toContain('<h3>Evidence and run details</h3>');
  });

  it('preserves legacy narrative, missing-section clarity and technical JSON opt-in', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Original summary', details: { sections: { savings: { status: 'unavailable' } } },
    }));
    expect(html).toContain('Original summary');
    expect(html).toContain('Legacy report');
    expect(html).toContain('not a zero result');
    expect(html).toContain('Timestamp unavailable');
    expect(html).toContain('<summary>Raw evidence JSON</summary>');
  });

  it('tolerates malformed and unfinished saved UI payloads', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: '', details: { agent_response: { content: '## Executive summary\nGood.\n## Spend\n<!--ui:metric-->null<!--/ui-->\n## Savings\n<!--ui:metric-->{' } },
    }));
    expect(html).toContain('Good.');
    expect(html).toContain('incomplete or unavailable');
    expect(html).not.toContain('gen-ui-pending');
  });

  it.each([
    '<!--ui:table-->{"columns":[],"rows":"invalid"}<!--/ui-->',
    '<!--ui:metric-->{"value":{"bad":"object"}}<!--/ui-->',
    '<!--ui:steps-->{"steps":[null]}<!--/ui-->',
    '<!--ui:unknown-->{"value":1}<!--/ui-->',
  ])('does not crash or silently hide malformed saved block %s', malformed => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Summary.', details: { agent_response: { content: `## Spend\n${malformed}` } },
    }));
    expect(html).toContain('incomplete or unavailable');
    expect(html).toContain('Summary.');
  });

  it.each([
    '{"raw_report_payload": invalid}',
    '{"raw_report_payload": 1,}',
    '{"raw_report_payload":',
  ])('replaces undecodable closed marked JSON with report fallback: %s', payload => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Summary.', details: { agent_response: {
        content: `## Executive summary\nBefore.\n<!--ui:metric-->${payload}<!--/ui-->\nAfter.\n## Spend\n<!--ui:metric-->{"label":"Valid spend","value":"12 USD"}<!--/ui-->`,
      } },
    }));
    const readerContent = html.slice(0, html.indexOf('<summary>Report details</summary>'));
    expect(readerContent).toContain('Before.');
    expect(readerContent).toContain('After.');
    expect(readerContent).toContain('incomplete or unavailable');
    expect(readerContent).not.toContain('raw_report_payload');
    expect(readerContent).toContain('gen-ui-metric');
    expect(readerContent).toContain('12 USD');
    expect(html).toContain('raw_report_payload'); // Preserved only in technical JSON.
  });

  it.each([false, true])('uses a non-atomic labelled chart group and retains controls, contentOnly=%s', contentOnly => {
    const html = renderToStaticMarkup(createElement(ChatBubble, {
      role: 'assistant', content: '', contentOnly,
      chartData: 'A'.repeat(120), chartFormat: 'png', chartType: 'time_series_anomaly',
    }));
    expect(html).toContain('role="group" aria-label="Charts and visualizations"');
    expect(html).not.toContain('role="img" aria-label="Charts and visualizations"');
    expect(html).toContain('aria-label="Download chart"');
    expect(html).toContain('aria-label="View chart fullscreen"');
    expect(html).toContain('alt="time_series_anomaly"');
  });

  it('labels current failure separately from historical successful evidence and stale input', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: '## Weekly Spend\nLegacy spend.\n## Cost Anomalies\nHistorical signal.',
      details: { sections: {
        header: { status: 'unavailable', provenance: { current_status: 'failed', current_failure: { code: '429' }, prior_success_at: '2026-10-01T09:00:00Z', current_updated_at: '2026-10-04T09:00:00Z' } },
        cost_anomalies: { status: 'stale', reason: 'input_stale', provenance: { collected_at: '2026-10-01T09:00:00Z' } },
      } },
    }));
    expect(html).toContain('Source failed for this report');
    expect(html).not.toContain('Latest source failed');
    expect(html).toContain('rate-limited');
    expect(html).toContain('Last successful evidence');
    expect(html).toContain('Historical only');
    expect(html).toContain('Stale evidence');
    expect(html).toContain('too old to use');
    expect(html).toContain('Historical signal.');
  });

  it('leaves live chat message chrome and rendering unchanged by default', () => {
    const html = renderToStaticMarkup(createElement(ChatBubble, { role: 'assistant', content: '**Live chat**' }));
    expect(html).toContain('jzy-chat-bubble jzy-agent');
    expect(html).toContain('Copy message');
    expect(html).toContain('Helpful');
    expect(html).toContain('<strong>Live chat</strong>');
    expect(html).toContain('AI-generated content may be inaccurate.');
  });

  it('keeps source issues visible once and keeps dates, windows, age and latest failure collapsed', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: '## Executive summary\nPartial report.\n## Cost Review\nunavailable:cost_query_failed',
      generatedAt: '2026-10-04T09:00:00Z',
      details: { evidence_window: { start: '2026-09-27', end: '2026-10-04' }, sections: {
        cost: { status: 'stale', reason: 'input_stale', provenance: {
          collected_at: '2026-10-01T09:00:00Z', current_status: 'failed',
          current_updated_at: '2026-10-04T08:00:00Z',
          current_failure: { code: 'cost_query_failed', message: 'HTTP 429' },
          source_window: { start: '2026-08-17', end: '2026-10-01' },
        } },
      } },
    }));
    const sourceDisclosure = html.slice(html.indexOf('weekly-digest__source'), html.indexOf('</details>', html.indexOf('weekly-digest__source')));
    expect(sourceDisclosure).toContain('Stale evidence');
    expect(sourceDisclosure).toContain('rate-limited');
    expect(sourceDisclosure).not.toContain('cost_query_failed');
    expect(sourceDisclosure).not.toContain('HTTP 429');
    expect(sourceDisclosure).not.toContain('administrator');
    expect(html.match(/<details class="weekly-digest__disclosure weekly-digest__source"/g)).toHaveLength(1);
    const info = reportInfo(html);
    expect(info).not.toContain('source issue');
    expect(info).toContain('Generated');
    expect(info).toContain('Report window: 2026-09-27 to 2026-10-04');
    expect(info).not.toContain('Stale evidence');
    expect(info).not.toContain('Source window');
    const costSection = html.slice(html.indexOf('<h3>Cost Review</h3>'), html.indexOf('<h3>Rightsizing</h3>'));
    expect(costSection).toContain('Source window: 2026-08-17 to 2026-10-01');
    expect(costSection).toContain('Evidence collected');
    expect(costSection).toContain('old');
    expect(costSection).toContain('Latest source run: failed');
    expect(info).not.toContain('cost_query_failed');
    expect(info).not.toContain('HTTP 429');
    expect(costSection).not.toContain('cost_query_failed');
    expect(costSection).not.toContain('HTTP 429');
    const readerContent = html.slice(0, html.indexOf('<summary>Report details</summary>'));
    expect(readerContent).not.toContain('unavailable:cost_query_failed');
    expect(html).toContain('unavailable:cost_query_failed');
    expect(html).not.toMatch(/<details[^>]*\sopen(?:[=\s>])/);
  });

  it('refines the default-off legacy format without requiring new backend fields or captured response', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Legacy executive narrative.\n## Weekly Spend\nunavailable:cost_query_failed\n## Savings\nRecorded savings.\n## Cost Review\nunavailable:cost_query_failed\n## VM Rightsizing\nRecorded VMs.\n## Cost Anomalies\nunavailable:upstream_query_failed',
      details: {},
    }));
    const readerContent = html.slice(0, html.indexOf('<summary>Report details</summary>'));
    const sourceDisclosure = html.slice(html.indexOf('weekly-digest__source'), html.indexOf('</details>', html.indexOf('weekly-digest__source')));
    expect(sourceDisclosure).toContain('cost collection');
    expect(sourceDisclosure).toContain('source query');
    expect(reportInfo(html)).not.toContain('Evidence timestamp and age unavailable');
    expect(readerContent).toContain('Source timestamp and age not recorded');
    expect(readerContent).not.toMatch(/cost_query_failed|upstream_query_failed|unavailable:/);
    expect(readerContent).toContain('<summary>Optimization');
    expect(readerContent).toContain('<summary>Anomalies');
    expect(readerContent).toContain('Recorded VMs.');
    expect(html).not.toMatch(/<details[^>]*\sopen(?:[=\s>])/);
    expect(html).toContain('Not recorded” means per-source provenance was not saved');
    expect(new JSDOM(html).window.document.querySelector('.weekly-digest__availability')?.textContent).toContain('Not recorded');
  });

  it('never reports zero anomalies without available section evidence and an anomalies array', () => {
    const render = (anomalySection: Record<string, unknown>) => renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'A concise report overview.', details: { sections: { cost_anomalies: anomalySection } },
    }));
    const missing = render({ status: 'available', data: { lookback_days: 30 } });
    expect(missing).toContain('Anomaly evidence was not included');
    expect(missing).not.toContain('0 found');

    const unavailable = render({ status: 'unavailable', data: { anomalies: [] } });
    expect(unavailable).toContain('Unavailable');
    expect(unavailable).not.toContain('0 found');

    const stale = render({ status: 'stale', data: { anomalies: [] } });
    expect(stale).toContain('Stale evidence');
    expect(stale).not.toContain('0 found');
  });

  it('keeps report info, evidence, original response and JSON inside one collapsed Report details row', () => {
    const html = renderToStaticMarkup(createElement(WeeklyDigestReport, {
      summary: 'Narrative.', details: { total_cost: 12, agent_response: { content: 'Narrative.' } },
    }));
    const reportDetails = html.slice(html.indexOf('<details class="weekly-digest__disclosure weekly-digest__technical">'), html.indexOf('AI-generated content'));
    expect(reportDetails).toContain('<summary>Report details</summary>');
    expect(reportDetails).toContain('Report info');
    expect(reportDetails).toContain('Evidence and run details');
    expect(reportDetails).toContain('<summary>Raw evidence JSON</summary>');
    expect(reportDetails).not.toContain('<summary>Report info</summary>');
    expect(reportDetails).not.toContain('<summary>Evidence and run details</summary>');
  });
});
