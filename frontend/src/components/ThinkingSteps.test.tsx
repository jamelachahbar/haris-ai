// @vitest-environment jsdom

import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ThinkingSteps from './ThinkingSteps';
import type { ThinkingStep } from '../contexts/CopilotContext';
import { completeThinkingSteps, expireAwaitingApprovals, mergeThinkingSteps, reduceThinkingSteps, toolProgressStatus } from '../utils/thinkingSteps';

function activityEvent(callId: string, phase = 'running', extra = {}) {
  return { event_type: phase === 'running' || phase === 'awaiting_approval' ? 'tool_call_start' : 'tool_result',
    content: 'Running call_tool...', status: 'completed', activity: {
      call_id: callId, tool_name: 'call_tool', source: 'Toolbox', target_tool: 'learn.microsoft_docs_search',
      phase, inputs: {}, ...extra,
    } };
}

describe('correlated tool activity reducer', () => {
  it('closes approvals the server lost without touching finished rows', () => {
    let steps = reduceThinkingSteps([], activityEvent('done', 'completed'));
    steps = reduceThinkingSteps(steps, activityEvent('lost', 'awaiting_approval'));
    const expired = expireAwaitingApprovals(steps, 'no longer pending');
    expect(expired.map(step => [step.activity?.phase, step.status])).toEqual([['completed', 'completed'], ['failed', 'failed']]);
    expect(expired[1].activity?.result_summary).toBe('no longer pending');
  });

  it('preserves actual payloads through same-call updates and approval history', () => {
    const input = JSON.stringify({ query: 'Resources | take 3', parameters: { limit: 3 } }, null, 2);
    const result = JSON.stringify({ rows: [{ name: 'vm-prod', cost: 42.5 }] }, null, 2);
    let steps = reduceThinkingSteps([], activityEvent('payload', 'awaiting_approval', { input_payload: input, input_payload_truncated: false }));
    steps = reduceThinkingSteps(steps, activityEvent('payload', 'running'));
    const completed = reduceThinkingSteps(steps, activityEvent('payload', 'completed', { result_payload: result, result_payload_truncated: false }));
    steps = mergeThinkingSteps(steps, completed);
    steps = reduceThinkingSteps(steps, activityEvent('payload', 'completed'));
    expect(steps).toHaveLength(1);
    expect(steps[0].activity).toMatchObject({ input_payload: input, result_payload: result, input_payload_truncated: false, result_payload_truncated: false, phase: 'completed' });
  });

  it('bounds oversized strings and keeps truncation flags consistent with replacement previews', () => {
    let steps = reduceThinkingSteps([], activityEvent('payload', 'running', { input_payload: 'q'.repeat(24159), input_payload_truncated: false }));
    expect(steps[0].activity?.input_payload).toBe('q'.repeat(8192));
    expect(steps[0].activity?.input_payload_truncated).toBe(true);
    steps = reduceThinkingSteps(steps, activityEvent('payload', 'completed', { input_payload: 'short', result_payload: 'r'.repeat(8192), result_payload_truncated: true }));
    expect(steps[0].activity?.input_payload_truncated).toBeUndefined();
    expect(steps[0].activity?.result_payload).toHaveLength(8192);
    expect(steps[0].activity?.result_payload_truncated).toBe(true);
  });

  it.each([null, 42, {}, ['payload']])('ignores malformed optional payload fields without losing failure %j', value => {
    const steps = reduceThinkingSteps([], activityEvent('bad-payload', 'failed', { input_payload: value, result_payload: value, input_payload_truncated: 'true', result_payload_truncated: 1 }));
    expect(steps[0].activity?.phase).toBe('failed');
    expect(steps[0].status).toBe('failed');
    expect(steps[0].activity?.input_payload).toBeUndefined();
    expect(steps[0].activity?.result_payload).toBeUndefined();
    expect(steps[0].activity?.input_payload_truncated).toBeUndefined();
    expect(steps[0].activity?.result_payload_truncated).toBeUndefined();
  });

  it.each(['failed', 'rejected'])('accepts enhanced same-phase %s metadata without reopening terminal state', phase => {
    let steps = reduceThinkingSteps([], activityEvent('terminal', phase));
    steps = reduceThinkingSteps(steps, activityEvent('terminal', phase, { result_payload: '{"error":{"code":"AccessDenied"}}' }));
    steps = reduceThinkingSteps(steps, activityEvent('terminal', 'running', { result_payload: 'late running' }));
    expect(steps).toHaveLength(1);
    expect(steps[0].activity?.phase).toBe(phase);
    expect(steps[0].activity?.result_payload).toBe('{"error":{"code":"AccessDenied"}}');
  });

  it('updates fragments and result in one stable row, keeping parallel names separate', () => {
    let steps = reduceThinkingSteps([], activityEvent('one'));
    const timestamp = steps[0].timestamp;
    steps = reduceThinkingSteps(steps, activityEvent('two'));
    steps = reduceThinkingSteps(steps, activityEvent('one', 'running', { inputs: { query: 'cost' } }));
    steps = reduceThinkingSteps(steps, activityEvent('one', 'completed', { inputs: { query: 'cost' }, duration_ms: 12, result_summary: 'Received 3 items.' }));
    expect(steps).toHaveLength(2);
    expect(steps[0].timestamp).toBe(timestamp);
    expect(steps[0].activity).toMatchObject({ inputs: { query: 'cost' }, duration_ms: 12, phase: 'completed' });
    expect(steps[1].activity?.phase).toBe('running');
  });

  it.each(['completed', 'failed', 'rejected'])('handles result first and replay without reopening %s', phase => {
    let steps = reduceThinkingSteps([], activityEvent('one', phase));
    steps = reduceThinkingSteps(steps, activityEvent('one'));
    steps = reduceThinkingSteps(steps, activityEvent('one', phase));
    expect(steps).toHaveLength(1);
    expect(steps[0].activity?.phase).toBe(phase);
    expect(completeThinkingSteps(steps)[0].activity?.phase).toBe(phase);
    if (phase === 'rejected') expect(reduceThinkingSteps(steps, activityEvent('one', 'completed'))[0].activity?.phase).toBe('rejected');
  });

  it.each(['running', 'awaiting_approval'])('does not infer completion from assistant text for %s', phase => {
    const steps = reduceThinkingSteps([], activityEvent('one', phase));
    expect(completeThinkingSteps(steps)[0].status).toBe('pending');
    expect(mergeThinkingSteps(steps, completeThinkingSteps(steps))).toHaveLength(1);
    expect(reduceThinkingSteps(steps, activityEvent('one'))[0].activity?.phase).toBe('running');
  });

  it.each([null, [], { phase: 'unknown' }, { call_id: 7 }, { source: { toString: 'invalid' } }, { inputs: { nested: {} } }, { duration_ms: -1 }, { result_summary: 'x'.repeat(241) }])('falls back safely for invalid metadata %j', invalid => {
    const event = activityEvent('bad');
    const steps = reduceThinkingSteps([], { ...event, activity: invalid && !Array.isArray(invalid) ? { ...event.activity, ...invalid } : invalid });
    expect(steps[0].activity).toBeUndefined();
    expect(steps[0].description).toBe(event.content);
  });

  it('merges history snapshots in place, preserving failures and local tool identity', () => {
    const failed = reduceThinkingSteps([], activityEvent('failed', 'failed'));
    const running = reduceThinkingSteps(failed, activityEvent('other'));
    const snapshot = completeThinkingSteps(running);
    const result = reduceThinkingSteps(snapshot, activityEvent('other', 'completed'));
    const history = mergeThinkingSteps(snapshot, result);
    expect(history.map(step => step.activity?.phase)).toEqual(['failed', 'completed']);
    const local = reduceThinkingSteps([], activityEvent('local', 'running', { source: 'Tool', tool_name: 'unknown_local_tool', target_tool: undefined }));
    expect(local[0].description).toBe('unknown_local_tool');
    expect(local[0].activity?.source).toBe('Tool');
  });
});

describe('tool progress failure lifecycle', () => {
  it('preserves explicit and legacy failures across later progress and assistant completion', () => {
    const event = { event_type: 'tool_result', tool_name: 'cost__get_cost_for_resource', status: 'failed', content: 'Cost service throttled' };
    const failed: ThinkingStep = { id: 'cost', description: event.content, content: event.content, status: toolProgressStatus(event), timestamp: 1 };
    const pending: ThinkingStep = { id: 'next', description: 'Checking scope', content: 'Checking scope', status: 'pending', timestamp: 2 };
    expect(completeThinkingSteps(completeThinkingSteps([failed, pending])).map(s => s.status)).toEqual(['failed', 'completed']);
    expect(mergeThinkingSteps([failed], completeThinkingSteps([pending])).map(s => s.status)).toEqual(['failed', 'completed']);
    expect(toolProgressStatus({ tool_name: 'cost', content: 'cost failed: check access' })).toBe('failed');
    expect(toolProgressStatus({ event_type: 'tool_result', status: 'completed' })).toBe('completed');
    expect(toolProgressStatus({ content: 'Searching failed resources' })).toBe('pending');
    expect(toolProgressStatus({ tool_name: 'cost', content: 'another tool failed: cost' })).toBe('pending');
  });

  it.each(['light', 'dark'])('shows honest accessible failure summary in %s mode and supports keyboard expansion', async theme => {
    vi.useFakeTimers();
    document.documentElement.dataset.theme = theme;
    Object.defineProperty(globalThis, 'IS_REACT_ACT_ENVIRONMENT', { configurable: true, value: true });
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const failed: ThinkingStep = { id: 'cost', description: 'Cost tool failed: service throttled', content: 'Cost tool failed: service throttled', status: 'failed', timestamp: 1 };
    const pending: ThinkingStep = { id: 'next', description: 'Checking scope', content: 'Checking scope', status: 'pending', timestamp: 2 };
    try {
      await act(async () => root.render(createElement(ThinkingSteps, { steps: [failed, pending] })));
      expect(host.querySelector('[role="status"]')?.textContent).toBe('Working');
      expect(host.querySelectorAll('.ts-step.ts-step-failed')).toHaveLength(1);
      expect(host.querySelectorAll('.ts-spinner')).toHaveLength(1);

      await act(async () => root.render(createElement(ThinkingSteps, { steps: completeThinkingSteps([failed, pending]), isCompleted: true })));
      expect(host.querySelector('[role="status"]')?.textContent).toBe('Finished with errors');
      expect(host.querySelector('.ts-spinner')).toBeNull();
      expect(host.querySelector('.ts-failure-label')?.textContent).toBe('Failed');
      expect(host.querySelectorAll('.ts-status-icon.ts-step-completed')).toHaveLength(1);
      await act(async () => vi.advanceTimersByTime(1200));
      const summary = host.querySelector('[role="button"]');
      expect(summary?.getAttribute('aria-label')).toBe('Finished with errors (1 failed). Expand steps.');
      expect(summary?.parentElement?.classList.contains('ts-has-errors')).toBe(true);
      expect(summary?.getAttribute('aria-expanded')).toBe('false');
      await act(async () => summary?.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true })));
      expect(host.querySelector('[role="button"]')?.getAttribute('aria-expanded')).toBe('true');
      expect(host.querySelectorAll('.ts-status-icon.ts-step-failed')).toHaveLength(1);
    } finally {
      await act(async () => root.unmount());
      host.remove();
      vi.useRealTimers();
    }
  });
});

describe('mounted Toolbox activity', () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
  const render = async (steps: ThinkingStep[], isCompleted = false) => {
    await act(async () => root.render(createElement(ThinkingSteps, { steps, isCompleted })));
  };

  it('displays the mapped native server name without changing execution details', async () => {
    const key = `native_${'a'.repeat(64)}`;
    const tool = `${key}___query_costs`;
    const steps = reduceThinkingSteps([], activityEvent('native', 'running', { source: 'Tool', tool_name: tool, target_tool: undefined }));
    await act(async () => root.render(createElement(ThinkingSteps, { steps, serverNames: { [key]: 'Azure Resource Manager MCP' } })));
    expect(host.querySelector('.ts-activity-name')?.textContent).toBe('Azure Resource Manager MCP · query_costs');
    await act(async () => host.querySelector<HTMLButtonElement>('.ts-activity-header')!.click());
    expect(host.querySelector('.ts-activity-details')?.textContent).toContain(tool);
    await render(steps);
    expect(host.querySelector('.ts-activity-name')?.textContent).toBe(tool);
  });

  it.each(['light', 'dark'])('keeps payload disclosures collapsed and inspection stable through approval completion in %s mode', async theme => {
    document.documentElement.dataset.theme = theme;
    const input = '{"query":"Resources | take 3","limit":3}';
    const result = '{"rows":[{"name":"vm-prod","cost":42.5}]}';
    let steps = reduceThinkingSteps([], activityEvent('payload', 'awaiting_approval', { input_payload: input }));
    await render(steps);
    await act(async () => host.querySelector<HTMLButtonElement>('.ts-activity-header')!.click());
    const inputDetails = host.querySelector<HTMLDetailsElement>('details')!;
    expect(inputDetails.open).toBe(false);
    expect(inputDetails.querySelector('summary')?.textContent).toBe('Input payload');
    expect(inputDetails.querySelector('pre')?.textContent).toBe(input);
    await act(async () => inputDetails.querySelector('summary')!.click());
    expect(inputDetails.open).toBe(true);
    const preview = inputDetails.querySelector('pre')!;
    preview.focus();
    steps = reduceThinkingSteps(steps, activityEvent('payload', 'running'));
    await render(steps);
    steps = mergeThinkingSteps(steps, reduceThinkingSteps(steps, activityEvent('payload', 'completed', { result_payload: result, result_summary: 'Received 1 row.' })));
    await render(steps, true);
    await act(async () => vi.advanceTimersByTime(5000));
    const disclosures = [...host.querySelectorAll<HTMLDetailsElement>('details')];
    expect(host.querySelectorAll('.ts-activity')).toHaveLength(1);
    expect(disclosures).toHaveLength(2);
    expect(disclosures[0]).toBe(inputDetails);
    expect(disclosures[0].open).toBe(true);
    expect(disclosures[1].open).toBe(false);
    expect(document.activeElement).toBe(preview);
    expect(host.querySelector('.ts-activity-header')?.getAttribute('aria-expanded')).toBe('true');
    expect(host.querySelector('.ts-completed-summary')).toBeNull();
    expect(host.textContent).not.toContain('Received 1 row.');
    await act(async () => disclosures[1].querySelector('summary')!.click());
    expect(disclosures[1].open).toBe(true);
    expect(disclosures[1].querySelector('pre')?.textContent).toBe(result);
    expect(disclosures[1].querySelector('pre')?.getAttribute('aria-label')).toBe('Result payload');
  });

  it('stays working between tool calls and completes only when the run ends', async () => {
    let steps = reduceThinkingSteps([], activityEvent('first', 'completed'));
    await render(steps);
    await act(async () => vi.advanceTimersByTime(5000));
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Working');
    expect(host.querySelector('.ts-header')?.getAttribute('aria-expanded')).toBe('true');
    expect(host.querySelector('.ts-container')?.classList.contains('ts-done')).toBe(false);
    expect(host.querySelector<HTMLElement>('.ts-progress-fill')?.style.width).not.toBe('100%');
    steps = reduceThinkingSteps(steps, activityEvent('second', 'completed'));
    await render(steps);
    await act(async () => vi.advanceTimersByTime(5000));
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Working');
    await render(steps, true);
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Completed');
    expect(host.querySelector('.ts-container')?.classList.contains('ts-done')).toBe(true);
    await act(async () => vi.advanceTimersByTime(5000));
    expect(host.querySelector('.ts-header')?.getAttribute('aria-expanded')).toBe('false');
  });

  it('renders safe failed payload as literal text, never HTML, links, or frames', async () => {
    const payload = '{"error":{"code":"AccessDenied","message":"<script>unsafe()</script><img src=x onerror=unsafe()> https://example.com"}}';
    await render(reduceThinkingSteps([], activityEvent('failed', 'failed', { result_payload: payload })), true);
    await act(async () => host.querySelector<HTMLButtonElement>('.ts-activity-header')!.click());
    const details = host.querySelector<HTMLDetailsElement>('details')!;
    expect(details.open).toBe(false);
    await act(async () => details.querySelector('summary')!.click());
    expect(details.querySelector('pre')?.textContent).toBe(payload);
    expect(host.querySelector('script, img, a, iframe')).toBeNull();
    expect(host.querySelector('.ts-activity-phase')?.textContent).toBe('Failed');
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Finished with errors');
  });

  it('bounds direct model payloads and labels truncated previews only inside disclosures', async () => {
    const steps = reduceThinkingSteps([], activityEvent('long', 'completed'));
    steps[0].activity!.result_payload = 'KqlReference'.repeat(2200);
    await render(steps, true);
    await act(async () => host.querySelector<HTMLButtonElement>('.ts-activity-header')!.click());
    const details = host.querySelector<HTMLDetailsElement>('details')!;
    expect(details.open).toBe(false);
    expect(details.querySelector('.ts-payload-notice')?.textContent).toBe('Truncated preview');
    expect(details.querySelector('pre')?.textContent).toHaveLength(8192);
    expect(details.querySelector('pre')?.tabIndex).toBe(0);
    expect(details.querySelector('pre')?.getAttribute('role')).toBe('region');
  });

  it('reports missing recorded payload rather than showing only a character count', async () => {
    const legacy = reduceThinkingSteps([], { event_type: 'tool_result', content: 'old completed', status: 'completed' });
    await render(reduceThinkingSteps(legacy, activityEvent('no-payload', 'completed', { result_summary: 'Received text (24,159 characters).' })), true);
    await act(async () => host.querySelector<HTMLButtonElement>('.ts-activity-header')!.click());
    expect(host.querySelector('details')).toBeNull();
    expect(host.textContent).not.toContain('Input payload');
    expect(host.textContent).toContain('Result payload was not recorded for this activity.');
    expect(host.textContent).not.toContain('24,159 characters');
  });

  it('shows actual long-reference payload in a collapsed disclosure instead of its character count', async () => {
    const reference = ('KQL reference: Costs | summarize sum(Cost) by Service.\n'.repeat(500)).slice(0, 24159);
    await render(reduceThinkingSteps([], activityEvent('reference', 'completed', {
      source: 'Tool', tool_name: 'get_kql_reference', target_tool: undefined,
      input_payload: '{}', result_payload: reference.slice(0, 8192), result_payload_truncated: true,
      result_summary: 'Received text (24,159 characters).',
    })), true);
    await act(async () => host.querySelector<HTMLButtonElement>('.ts-activity-header')!.click());
    const resultDetails = host.querySelectorAll<HTMLDetailsElement>('details')[1];
    expect(resultDetails.open).toBe(false);
    expect(resultDetails.querySelector('summary')?.textContent).toBe('Result payload');
    expect(resultDetails.querySelector('pre')?.textContent).toBe(reference.slice(0, 8192));
    expect(host.textContent).not.toContain('24,159 characters');
    await act(async () => resultDetails.querySelector('summary')!.click());
    expect(resultDetails.open).toBe(true);
  });

  it.each(['light', 'dark'])('preserves independent row expansion and focus through updates in %s mode', async theme => {
    document.documentElement.dataset.theme = theme;
    let steps = reduceThinkingSteps([], activityEvent('one'));
    steps = reduceThinkingSteps(steps, activityEvent('two'));
    await render(steps);
    const [first, second] = [...host.querySelectorAll<HTMLButtonElement>('.ts-activity-header')];
    first.focus();
    expect(first.tagName).toBe('BUTTON');
    expect(first.type).toBe('button');
    await act(async () => first.click());
    expect(first.getAttribute('aria-expanded')).toBe('true');
    expect(second.getAttribute('aria-expanded')).toBe('false');
    const detailsId = first.getAttribute('aria-controls')!;
    expect(document.getElementById(detailsId)?.hidden).toBe(false);
    steps = reduceThinkingSteps(steps, activityEvent('one', 'running', { inputs: { query: '<img src=x onerror=alert(1)>', limit: 3, enabled: true, cursor: null } }));
    steps = reduceThinkingSteps(steps, activityEvent('one', 'completed', { inputs: { query: '<img src=x onerror=alert(1)>' }, result_payload: '<script>unsafe()</script>', duration_ms: 0 }));
    steps = reduceThinkingSteps(steps, activityEvent('two', 'completed'));
    await render(steps, true);
    await act(async () => vi.advanceTimersByTime(5000));
    expect(host.querySelectorAll('.ts-activity')).toHaveLength(2);
    expect(host.querySelector('.ts-activity-header')).toBe(first);
    expect(document.activeElement).toBe(first);
    expect(first.getAttribute('aria-expanded')).toBe('true');
    expect(first.getAttribute('aria-controls')).toBe(detailsId);
    expect(second.getAttribute('aria-expanded')).toBe('false');
    expect(host.querySelector('.ts-counter')?.textContent).toBe('2/2');
    expect(host.querySelector('.ts-activity-section pre')?.textContent).toContain('<img src=x onerror=alert(1)>');
    expect(host.querySelector('pre[aria-label="Result payload"]')?.textContent).toBe('<script>unsafe()</script>');
    expect(host.querySelector('img, script')).toBeNull();
    expect(first.textContent).toContain('0 ms');
    expect(host.querySelector('.ts-activity-details')?.textContent).toContain('call_tool');
    await act(async () => second.click());
    expect(first.getAttribute('aria-expanded')).toBe('true');
    expect(second.getAttribute('aria-expanded')).toBe('true');
  });

  it.each([
    ['running', 'Not confirmed', '0/1'],
    ['awaiting_approval', 'Awaiting approval', '0/1'],
    ['rejected', 'Rejected', '1/1'],
    ['failed', 'Failed', '1/1 · 1 failed'],
  ])('keeps %s honest after assistant finalization and DONE', async (phase, label, count) => {
    const steps = completeThinkingSteps(reduceThinkingSteps([], activityEvent('one', phase)));
    await render(steps, true);
    expect(host.querySelector('.ts-activity-phase')?.textContent).toBe(label);
    expect(host.querySelector('.ts-counter')?.textContent).toBe(count);
    const button = host.querySelector<HTMLButtonElement>('.ts-activity-header')!;
    await act(async () => button.click());
    await act(async () => vi.advanceTimersByTime(1500));
    expect(host.querySelector('.ts-activity-phase')?.textContent).toBe(label);
    expect(host.querySelector('.ts-activity-completed')).toBeNull();
    expect(host.querySelector('.ts-activity-duration')).toBeNull();
    expect(host.querySelector('.ts-activity-section')).toBeNull();
    if (phase === 'rejected') expect(host.querySelector('.ts-done')).toBeNull();
  });

  it('does not auto-collapse when focus is inside the group without expansion', async () => {
    await render(reduceThinkingSteps([], activityEvent('one', 'completed')), true);
    host.querySelector<HTMLButtonElement>('.ts-activity-header')!.focus();
    await act(async () => vi.advanceTimersByTime(1500));
    expect(host.querySelector('.ts-completed-summary')).toBeNull();
  });

  it('preserves legacy failures in mixed summaries while counting tool invocations only', async () => {
    const failed: ThinkingStep = { id: 'legacy-failed', description: 'Legacy tool failed', content: 'Legacy tool failed', status: 'failed', timestamp: 1 };
    const steps = reduceThinkingSteps([failed], activityEvent('one', 'completed'));
    await render(steps, true);
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Finished with errors');
    expect(host.querySelector('.ts-counter')?.textContent).toBe('1/1 · 1 failed');
    expect(host.querySelector('.ts-step-failed')).not.toBeNull();
    await act(async () => vi.advanceTimersByTime(1500));
    expect(host.querySelector('.ts-header')?.textContent).toContain('Finished with errors');
  });

  it('keeps explicit group collapse when new fragments arrive and supports keyboard reopening', async () => {
    let steps = reduceThinkingSteps([], activityEvent('one'));
    await render(steps);
    const header = host.querySelector<HTMLButtonElement>('.ts-header')!;
    await act(async () => header.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })));
    expect(header.getAttribute('aria-expanded')).toBe('false');
    steps = reduceThinkingSteps(steps, activityEvent('one', 'running', { inputs: { query: 'cost' } }));
    await render(steps);
    expect(header.getAttribute('aria-expanded')).toBe('false');
    await act(async () => header.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true })));
    expect(header.getAttribute('aria-expanded')).toBe('true');
  });

  it.each(['light', 'dark'])('renders long identifiers and bounded details without fabricated previews in %s mode', async theme => {
    document.documentElement.dataset.theme = theme;
    host.style.width = '320px';
    const name = 'learn.' + 'long_tool_identifier_'.repeat(30);
    await render(reduceThinkingSteps([], activityEvent('one', 'completed', { target_tool: name, inputs: { query: 'word'.repeat(1000) } })), true);
    const button = host.querySelector<HTMLButtonElement>('.ts-activity-header')!;
    expect(button.textContent).toContain(name);
    await act(async () => button.click());
    expect(host.querySelector('pre')?.textContent).toContain('word'.repeat(1000));
    expect(host.textContent).not.toContain('Result summary');
    expect(host.querySelector('a, iframe')).toBeNull();
  });

  it.each(['light', 'dark'])('keeps one frame, header and mounted rows through automatic collapse and reopening in %s mode', async theme => {
    document.documentElement.dataset.theme = theme;
    let steps = reduceThinkingSteps([], activityEvent('one'));
    steps = reduceThinkingSteps(steps, activityEvent('two', 'completed'));
    steps = reduceThinkingSteps(steps, activityEvent('three', 'completed'));
    await render(steps);
    const frame = host.querySelector('.ts-container')!;
    const header = host.querySelector<HTMLButtonElement>('.ts-header')!;
    const list = host.querySelector<HTMLDivElement>('.ts-steps')!;
    const row = host.querySelector('.ts-activity-header');
    expect(header.parentElement).toBe(frame);
    expect(header.type).toBe('button');
    expect(header.getAttribute('aria-controls')).toBe(list.id);
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Working');
    steps = reduceThinkingSteps(steps, activityEvent('one', 'completed'));
    await render(steps, true);
    await act(async () => vi.advanceTimersByTime(1500));
    expect(host.querySelector('.ts-container')).toBe(frame);
    expect(host.querySelector('.ts-header')).toBe(header);
    expect(host.querySelector('.ts-activity-header')).toBe(row);
    expect(header.getAttribute('aria-expanded')).toBe('false');
    expect(list.hidden).toBe(true);
    expect(host.querySelector('[role="status"]')?.textContent).toBe('3 tools completed');
    expect(host.querySelector('.ts-counter')?.textContent).toBe('3/3');
    expect(host.querySelector('.ts-completed-summary')).toBeNull();
    await act(async () => header.click());
    expect(host.querySelector('.ts-container')).toBe(frame);
    expect(host.querySelector('.ts-header')).toBe(header);
    expect(header.getAttribute('aria-expanded')).toBe('true');
    expect(list.hidden).toBe(false);
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Completed');
  });

  it('preserves open input and result payloads and focus across explicit group collapse, updates and reopening', async () => {
    let steps = reduceThinkingSteps([], activityEvent('one', 'completed', { input_payload: '{"query":"cost"}', result_payload: '{"rows":[]}' }));
    await render(steps, true);
    const header = host.querySelector<HTMLButtonElement>('.ts-header')!;
    const row = host.querySelector<HTMLButtonElement>('.ts-activity-header')!;
    await act(async () => row.click());
    const payloads = [...host.querySelectorAll<HTMLDetailsElement>('details')];
    await act(async () => { payloads.forEach(payload => payload.querySelector('summary')!.click()); });
    header.focus();
    await act(async () => header.click());
    steps = reduceThinkingSteps(steps, activityEvent('two', 'awaiting_approval'));
    await render(steps);
    await act(async () => vi.advanceTimersByTime(5000));
    expect(header.getAttribute('aria-expanded')).toBe('false');
    expect(document.activeElement).toBe(header);
    await act(async () => header.click());
    expect(row.getAttribute('aria-expanded')).toBe('true');
    expect([...host.querySelectorAll('details')]).toEqual(payloads);
    expect(payloads.every(payload => payload.open)).toBe(true);
    expect(document.activeElement).toBe(header);
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Awaiting approval');
  });

  it.each([
    ['awaiting_approval', false, 'Awaiting approval', '1/2 · 1 failed'],
    ['awaiting_approval', true, 'Awaiting approval', '1/2 · 1 failed'],
    ['running', false, 'Working', '1/2 · 1 failed'],
    ['running', true, 'Not confirmed', '1/2 · 1 failed'],
    ['completed', true, 'Finished with errors', '2/2 · 1 failed'],
  ])('preserves failure count with %s and completed history=%s', async (phase, completed, status, count) => {
    let steps = reduceThinkingSteps([], activityEvent('failed', 'failed'));
    steps = reduceThinkingSteps(steps, activityEvent('next', phase));
    await render(steps, completed);
    expect(host.querySelector('[role="status"]')?.textContent).toBe(status);
    expect(host.querySelector('.ts-counter')?.textContent).toBe(count);
    expect(host.querySelector('.ts-activity-failed')).not.toBeNull();
  });

  it('keeps rejection neutral across collapse and reopening', async () => {
    let steps = reduceThinkingSteps([], activityEvent('one', 'completed'));
    steps = reduceThinkingSteps(steps, activityEvent('two', 'rejected'));
    await render(steps, true);
    const header = host.querySelector<HTMLButtonElement>('.ts-header')!;
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Finished with rejections');
    await act(async () => vi.advanceTimersByTime(1500));
    expect(host.querySelector('.ts-done')).toBeNull();
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Finished (1 rejected)');
    expect(host.querySelector('.ts-counter')?.textContent).toBe('2/2');
    await act(async () => header.click());
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Finished with rejections');
  });
});
