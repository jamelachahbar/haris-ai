import type { ThinkingStep, ToolActivity } from '../contexts/CopilotContext';

export function readToolActivity(value: unknown): ToolActivity | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const activity = value as Record<string, unknown>;
  if (typeof activity.call_id !== 'string' || !activity.call_id || activity.call_id.length > 200 ||
      typeof activity.tool_name !== 'string' || !activity.tool_name ||
      (activity.source !== 'Toolbox' && activity.source !== 'Tool') ||
      typeof activity.phase !== 'string' || !['running', 'completed', 'failed', 'awaiting_approval', 'rejected'].includes(activity.phase) ||
      !activity.inputs || typeof activity.inputs !== 'object' || Array.isArray(activity.inputs) ||
      !Object.values(activity.inputs).every(input => input === null || typeof input === 'string' ||
        typeof input === 'boolean' || (typeof input === 'number' && Number.isFinite(input))) ||
      (activity.target_tool !== undefined && typeof activity.target_tool !== 'string') ||
      (activity.result_summary !== undefined && (typeof activity.result_summary !== 'string' || activity.result_summary.length > 240)) ||
      (activity.duration_ms !== undefined && (typeof activity.duration_ms !== 'number' || !Number.isFinite(activity.duration_ms) || activity.duration_ms < 0))) return;
  return {
    call_id: activity.call_id,
    tool_name: activity.tool_name,
    source: activity.source as ToolActivity['source'],
    phase: activity.phase as ToolActivity['phase'],
    inputs: activity.inputs as ToolActivity['inputs'],
    target_tool: activity.target_tool as string | undefined,
    result_summary: activity.result_summary as string | undefined,
    duration_ms: activity.duration_ms as number | undefined,
    input_payload: typeof activity.input_payload === 'string' ? activity.input_payload.slice(0, 8192) : undefined,
    result_payload: typeof activity.result_payload === 'string' ? activity.result_payload.slice(0, 8192) : undefined,
    input_payload_truncated: typeof activity.input_payload === 'string' && activity.input_payload.length > 8192
      ? true : typeof activity.input_payload_truncated === 'boolean' ? activity.input_payload_truncated : undefined,
    result_payload_truncated: typeof activity.result_payload === 'string' && activity.result_payload.length > 8192
      ? true : typeof activity.result_payload_truncated === 'boolean' ? activity.result_payload_truncated : undefined,
  };
}

export function isActivityFinished(activity: ToolActivity): boolean {
  return ['completed', 'failed', 'rejected'].includes(activity.phase);
}

function mergeStep(previous: ThinkingStep, incoming: ThinkingStep): ThinkingStep {
  if (previous.activity && incoming.activity) {
    if (((previous.activity.phase === 'rejected' || previous.activity.phase === 'failed') && previous.activity.phase !== incoming.activity.phase) ||
      (isActivityFinished(previous.activity) && !isActivityFinished(incoming.activity))) return previous;
    return { ...incoming, timestamp: previous.timestamp, activity: {
      ...previous.activity, ...incoming.activity,
      result_summary: incoming.activity.result_summary ?? previous.activity.result_summary,
      duration_ms: incoming.activity.duration_ms ?? previous.activity.duration_ms,
      input_payload: incoming.activity.input_payload ?? previous.activity.input_payload,
      result_payload: incoming.activity.result_payload ?? previous.activity.result_payload,
      input_payload_truncated: incoming.activity.input_payload !== undefined
        ? incoming.activity.input_payload_truncated : previous.activity.input_payload_truncated,
      result_payload_truncated: incoming.activity.result_payload !== undefined
        ? incoming.activity.result_payload_truncated : previous.activity.result_payload_truncated,
    } };
  }
  return incoming;
}

export function reduceThinkingSteps(steps: ThinkingStep[], event: Record<string, unknown>): ThinkingStep[] {
  const activity = (event.event_type === 'tool_call_start' || event.event_type === 'tool_result')
    ? readToolActivity(event.activity) : undefined;
  const content = typeof event.content === 'string' ? event.content : '';
  const incoming: ThinkingStep = {
    id: activity ? `activity:${activity.call_id}` : `step-${Date.now()}-${Math.random()}`,
    description: activity ? activity.target_tool || activity.tool_name : content,
    content,
    timestamp: Date.now(),
    status: activity ? (activity.phase === 'failed' ? 'failed' : activity.phase === 'completed' ? 'completed' : 'pending') : toolProgressStatus(event),
    activity,
  };
  return mergeThinkingSteps(completeThinkingSteps(steps), [incoming]);
}

/** A lost approval (server restart, expiry) never resolves on its own; close those rows with a reason. */
export function expireAwaitingApprovals(steps: ThinkingStep[], reason: string): ThinkingStep[] {
  return steps.map(step => step.activity?.phase === 'awaiting_approval'
    ? { ...step, status: 'failed', activity: { ...step.activity, phase: 'failed', result_summary: reason.slice(0, 240) } }
    : step);
}

/** Terminal failures must survive later tool progress and assistant text. */
export function completeThinkingSteps(steps: ThinkingStep[]): ThinkingStep[] {
  return steps.map(step => !step.activity && step.status === 'pending' ? { ...step, status: 'completed' } : step);
}

/** Approval continuations append to the same answer without erasing earlier failures. */
export function mergeThinkingSteps(existing: ThinkingStep[] | undefined, incoming: ThinkingStep[]): ThinkingStep[] {
  const merged = [...(existing ?? [])];
  for (const step of incoming) {
    const index = merged.findIndex(previous => previous.id === step.id);
    if (index < 0) merged.push(step);
    else merged[index] = mergeStep(merged[index], step);
  }
  return merged;
}

export function toolProgressStatus(event: Record<string, unknown>): ThinkingStep['status'] {
  if (event.event_type === 'tool_result') {
    if (event.status === 'failed' || event.status === 'completed') return event.status;
  }
  // Backward compatibility for the exact older harness envelope, not prose mentioning failures.
  if (typeof event.tool_name === 'string' && typeof event.content === 'string') {
    if (event.content.startsWith(`${event.tool_name} failed:`)) return 'failed';
    if (event.content === `${event.tool_name} completed`) return 'completed';
  }
  return 'pending';
}
