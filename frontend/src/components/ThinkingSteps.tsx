/**
 * ThinkingSteps – Copilot Task Progress Component
 *
 * Design aligned with Microsoft Copilot UX Guidance:
 * @see https://learn.microsoft.com/en-us/microsoft-cloud/dev/copilot/isv/ux-guidance
 *
 * Principles applied:
 * - Transparency: clearly show what the system is doing and its progress
 * - Human in control: collapsible, expandable, non-intrusive
 * - No anthropomorphization: uses "Processing"/"Analyzing" not "Thinking"
 * - Collaborative UX: steps persist in history for review
 *
 * AG-UI Protocol lifecycle:
 *   Step model: { description, status: "pending" | "completed" | "failed" }
 *   Steps are rendered inline with their agent message.
 *   On completion they auto-collapse into a compact summary.
 *
 * @see https://aka.ms/haxtoolkit (HAX Design Library)
 * @see https://learn.microsoft.com/en-us/community/content/best-practices-ai-ux
 */

import React, { useState, useEffect, useRef, useId } from 'react';
import { ChevronRight16Regular, ChevronDown16Regular, Checkmark16Regular, Dismiss16Regular, Clock16Regular } from '@fluentui/react-icons';
import { ThinkingStep } from '../contexts/CopilotContext';
import { isActivityFinished } from '../utils/thinkingSteps';
import './ThinkingSteps.css';

/* ── SVG Icons ────────────────────────────────────────────── */

function FailureIcon() {
  return (
    <svg className="ts-icon" aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={3}>
      <path strokeLinecap="round" d="M6 6l12 12M18 6L6 18" />
    </svg>
  );
}

function CheckIcon() {
  return (
    <svg className="ts-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor">
      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
    </svg>
  );
}

function SpinnerIcon() {
  return (
    <svg className="ts-icon ts-spinner" width="14" height="14" viewBox="0 0 24 24" fill="none">
      <circle className="ts-spinner-track" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
      <path
        className="ts-spinner-head"
        fill="currentColor"
        d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
      />
    </svg>
  );
}

function QueueIcon() {
  return (
    <svg className="ts-icon ts-queue" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
      <circle cx="12" cy="12" r="3" />
    </svg>
  );
}

/* ── Component ─────────────────────────────────────────────── */

interface ThinkingStepsProps {
  steps: ThinkingStep[];
  isVisible?: boolean;
  collapsible?: boolean;
  serverNames?: Record<string, string>;
  /** If true, steps have finished and the component should auto-collapse */
  isCompleted?: boolean;
}

function ActivityRow({ step, isCompleted, onInspect, serverNames }: { step: ThinkingStep; isCompleted: boolean; onInspect: () => void; serverNames: Record<string, string> }) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const activity = step.activity!;
  const toolName = activity.target_tool || activity.tool_name;
  const nativeTool = /^(native_[a-f0-9]{64})_{2,}(.+)$/.exec(toolName);
  const label = nativeTool && serverNames[nativeTool[1]] ? `${serverNames[nativeTool[1]]} · ${nativeTool[2]}` : toolName;
  const phaseLabel = {
    running: isCompleted ? 'Not confirmed' : 'Running',
    completed: 'Completed',
    failed: 'Failed',
    awaiting_approval: 'Awaiting approval',
    rejected: 'Rejected',
  }[activity.phase];
  const Icon = activity.phase === 'completed' ? Checkmark16Regular : activity.phase === 'failed' ? Dismiss16Regular : Clock16Regular;
  return (
    <div className={`ts-activity ts-activity-${activity.phase}`} data-activity-expanded={expanded}>
      <button type="button" className="ts-activity-header" aria-expanded={expanded} aria-controls={detailsId}
        onClick={() => { onInspect(); setExpanded(previous => !previous); }}>
        {expanded ? <ChevronDown16Regular aria-hidden="true" /> : <ChevronRight16Regular aria-hidden="true" />}
        <Icon className="ts-activity-icon" aria-hidden="true" />
        <span className="ts-activity-name">{label}</span>
        <span className="ts-activity-source">{activity.source}</span>
        <span className="ts-activity-phase">{phaseLabel}</span>
        {activity.duration_ms !== undefined && <span className="ts-activity-duration">{activity.duration_ms} ms</span>}
      </button>
      <div id={detailsId} hidden={!expanded} className="ts-activity-details">
        <dl>
          <dt>Source</dt><dd>{activity.source}</dd>
          <dt>Execution tool</dt><dd>{activity.tool_name}</dd>
          {activity.target_tool && <><dt>Target tool</dt><dd>{activity.target_tool}</dd></>}
          <dt>Status</dt><dd>{phaseLabel}</dd>
          {activity.duration_ms !== undefined && <><dt>Duration</dt><dd>{activity.duration_ms} ms</dd></>}
        </dl>
        {(['input', 'result'] as const).map(kind => {
          const payload = activity[`${kind}_payload`];
          if (typeof payload !== 'string') return null;
          const label = kind === 'input' ? 'Input payload' : 'Result payload';
          const truncated = activity[`${kind}_payload_truncated`] === true || payload.length > 8192;
          return <details key={kind} className="ts-activity-payload" onToggle={onInspect}>
            <summary>{label}</summary>
            {truncated && <p className="ts-payload-notice">Truncated preview</p>}
            <pre tabIndex={0} role="region" aria-label={label}>{payload.slice(0, 8192)}</pre>
          </details>;
        })}
        {typeof activity.input_payload !== 'string' && Object.keys(activity.inputs).length > 0 && <div className="ts-activity-section"><span>Inputs</span><pre>{JSON.stringify(activity.inputs, null, 2)}</pre></div>}
        {typeof activity.result_payload !== 'string' && ['completed', 'failed'].includes(activity.phase) &&
          <p className="ts-payload-notice">Result payload was not recorded for this activity.</p>}
      </div>
    </div>
  );
}

const ThinkingSteps: React.FC<ThinkingStepsProps> = ({
  steps,
  isVisible = true,
  collapsible = true,
  isCompleted = false,
  serverNames = {},
}) => {
  const [isCollapsed, setIsCollapsed] = useState(false);
  const [autoCollapsed, setAutoCollapsed] = useState(false);
  const autoCollapseTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const userInspected = useRef(false);
  const stepsId = useId();

  // Auto-collapse into summary after all steps complete.
  // Per Copilot UX guidance: show result then reduce visual weight.
  useEffect(() => {
    const allDone = isCompleted && steps.length > 0 && steps.every(step => step.activity ? isActivityFinished(step.activity) : step.status !== 'pending');
    if (collapsible && allDone && !autoCollapsed && !userInspected.current) {
      autoCollapseTimer.current = setTimeout(() => {
        if (userInspected.current || containerRef.current?.contains(document.activeElement)) return;
        setAutoCollapsed(true);
        setIsCollapsed(true);
      }, 1200);
    }
    return () => {
      if (autoCollapseTimer.current) clearTimeout(autoCollapseTimer.current);
    };
  }, [steps, isCompleted, autoCollapsed, collapsible]);

  // Reset auto-collapse when new pending steps arrive
  useEffect(() => {
    if (!userInspected.current && steps.some(step => step.activity ? !isActivityFinished(step.activity) : step.status === 'pending')) {
      setAutoCollapsed(false);
      setIsCollapsed(false);
    }
  }, [steps]);

  if (!isVisible || steps.length === 0) return null;

  const countedSteps = steps.some(step => step.activity) ? steps.filter(step => step.activity) : steps;
  const completedCount = countedSteps.filter(step => step.activity ? step.activity.phase === 'completed' : step.status === 'completed').length;
  const failedCount = steps.filter(step => step.activity ? step.activity.phase === 'failed' : step.status === 'failed').length;
  const rejectedCount = countedSteps.filter(step => step.activity?.phase === 'rejected').length;
  const finishedCount = completedCount + countedSteps.filter(step => step.activity ? step.activity.phase === 'failed' : step.status === 'failed').length + rejectedCount;
  // Finished tools alone are not completion: the agent may still be choosing its next step.
  const allDone = isCompleted && finishedCount === countedSteps.length && steps.every(step => step.activity ? isActivityFinished(step.activity) : step.status !== 'pending');
  const progressPct = allDone ? 100 : (finishedCount / (countedSteps.length + 1)) * 100;
  const awaitingApproval = countedSteps.some(step => step.activity?.phase === 'awaiting_approval');
  const summary = failedCount ? `Finished with errors (${failedCount} failed)` : rejectedCount ? `Finished (${rejectedCount} rejected)` : `${completedCount} ${countedSteps[0]?.activity ? 'tool' : 'step'}${completedCount !== 1 ? 's' : ''} completed`;
  const statusLabel = allDone ? (failedCount ? 'Finished with errors' : rejectedCount ? 'Finished with rejections' : 'Completed') : awaitingApproval ? 'Awaiting approval' : isCompleted ? 'Not confirmed' : 'Working';

  return (
    <div ref={containerRef} className={`ts-container ${allDone && (!rejectedCount || failedCount) ? 'ts-done' : ''} ${failedCount ? 'ts-has-errors' : ''} ${rejectedCount ? 'ts-has-rejections' : ''}`}>
      {/* Header — Microsoft Copilot UX: clear system status */}
      <button
        type="button"
        className="ts-header"
        disabled={!collapsible}
        onClick={() => {
          if (collapsible) {
            userInspected.current = true;
            setIsCollapsed(prev => !prev);
            if (allDone && !isCollapsed) setAutoCollapsed(true);
          }
        }}
        role={collapsible ? 'button' : undefined}
        tabIndex={collapsible ? 0 : undefined}
        onKeyDown={collapsible ? e => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            userInspected.current = true;
            setIsCollapsed(prev => !prev);
          }
        } : undefined}
        aria-expanded={collapsible ? !isCollapsed : undefined}
        aria-controls={stepsId}
        aria-label={collapsible && isCollapsed && allDone ? `${summary}. Expand steps.` : undefined}
        style={{ cursor: collapsible ? 'pointer' : 'default' }}
      >
        {!allDone && <span className="ts-header-dot" />}
        {allDone && (failedCount ? <Dismiss16Regular className="ts-header-status-icon" aria-hidden="true" /> : rejectedCount ? <Clock16Regular className="ts-header-status-icon" aria-hidden="true" /> : <Checkmark16Regular className="ts-header-status-icon" aria-hidden="true" />)}
        <span className="ts-title">Activity</span>
        <span className="ts-group-status" role="status">{isCollapsed && allDone ? summary : statusLabel}</span>
        <span className="ts-counter">{finishedCount}/{countedSteps.length}{failedCount ? ` · ${failedCount} failed` : ''}</span>
        {collapsible && (isCollapsed ? <ChevronRight16Regular className="ts-chevron" aria-hidden="true" /> : <ChevronDown16Regular className="ts-chevron" aria-hidden="true" />)}
      </button>

      {/* Progress track */}
      {!isCollapsed && (
        <div className="ts-progress-track">
          <div className="ts-progress-fill" style={{ width: `${progressPct}%` }} />
        </div>
      )}

      {/* Step list */}
        <div className="ts-steps" id={stepsId} hidden={isCollapsed}>
          {steps.map((step, index) => {
            if (step.activity) return <ActivityRow key={step.id} step={step} isCompleted={isCompleted} serverNames={serverNames} onInspect={() => { userInspected.current = true; }} />;
            const isStepCompleted = step.status === 'completed';
            const isStepFailed = step.status === 'failed';
            const isCurrentPending =
              step.status === 'pending' &&
              index === steps.findIndex(s => s.status === 'pending');

            const stateClass = isStepFailed
              ? 'ts-step-failed'
              : isStepCompleted
              ? 'ts-step-completed'
              : isCurrentPending
                ? 'ts-step-active'
                : 'ts-step-pending';

            return (
              <div key={step.id} className={`ts-step ${stateClass}`}>
                {/* Status icon */}
                <div className={`ts-status-icon ${stateClass}`}>
                  {isStepFailed ? <FailureIcon /> : isStepCompleted ? <CheckIcon /> : isCurrentPending ? <SpinnerIcon /> : <QueueIcon />}
                </div>

                {/* Description */}
                <div className="ts-step-body">
                  <span className={`ts-step-text ${stateClass}`}>
                    {step.description || step.content}
                  </span>
                  {isStepFailed && <span className="ts-failure-label">Failed</span>}
                  {isCurrentPending && (
                    <span className="ts-processing">Processing…</span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
    </div>
  );
};

export default ThinkingSteps;
