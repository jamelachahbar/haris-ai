import { useMemo, useState, type ChangeEvent, type FormEvent } from 'react';
import { Input, MessageBar, MessageBarBody, MessageBarTitle, Spinner, Textarea } from '@fluentui/react-components';
import {
  ACTION_TYPES,
  NON_EXECUTABLE_TYPES,
  RISK_LEVELS,
  actionsApi,
  errorMessage,
  type ActionProposal,
  type ActionProposalCreate,
  type ActionType,
  type CreateRiskLevel,
} from '../api/harnessApi';

// Starter payloads that match the keys the backend executor reads
// (vm_size, tags, power_state) so a created proposal can complete the journey.
const TEMPLATES: Record<ActionType, { current: object; proposed: object }> = {
  vm_deallocate: { current: { power_state: 'running' }, proposed: { power_state: 'deallocated' } },
  vm_resize: { current: { vm_size: 'Standard_D4s_v5' }, proposed: { vm_size: 'Standard_D2s_v5' } },
  delete_unattached_disk: { current: { disk_state: 'Unattached' }, proposed: { action: 'delete' } },
  set_tag: { current: { tags: {} }, proposed: { tags: { 'cost-center': 'finops' } } },
  buy_reservation: { current: {}, proposed: { term: 'P1Y', quantity: 1 } },
};

const pretty = (v: object) => JSON.stringify(v, null, 2);

function humanize(value: string): string {
  return value.replace(/[_-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

function parseObject(text: string, label: string): { value?: Record<string, unknown>; error?: string } {
  if (!text.trim()) return { value: {} };
  try {
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { error: `${label} must be a JSON object.` };
    }
    return { value: parsed as Record<string, unknown> };
  } catch {
    return { error: `${label} is not valid JSON.` };
  }
}

function parseAmount(text: string): number | undefined {
  if (!text.trim()) return undefined;
  const n = Number(text);
  return Number.isFinite(n) ? n : undefined;
}

interface Props {
  demoMode: boolean;
  onCreated: (proposal: ActionProposal) => void;
  onCancel: () => void;
}

/**
 * Creates a proposal via POST /api/actions/proposals. The result is always
 * `proposed`; approval and execution stay explicit, separate human steps.
 */
export default function CreateProposalForm({ demoMode, onCreated, onCancel }: Props) {
  const [type, setType] = useState<ActionType>('vm_deallocate');
  const [target, setTarget] = useState('');
  const [currentText, setCurrentText] = useState(pretty(TEMPLATES.vm_deallocate.current));
  const [proposedText, setProposedText] = useState(pretty(TEMPLATES.vm_deallocate.proposed));
  const [savingsText, setSavingsText] = useState('');
  const [impactText, setImpactText] = useState('');
  const [environment, setEnvironment] = useState('development');
  const [risk, setRisk] = useState<CreateRiskLevel>('medium');
  const [source, setSource] = useState(demoMode ? 'demo_estimate' : 'manual_estimate');
  const [assumptions, setAssumptions] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [touched, setTouched] = useState(false);

  const current = useMemo(() => parseObject(currentText, 'Current'), [currentText]);
  const proposed = useMemo(() => parseObject(proposedText, 'Proposed'), [proposedText]);
  const savings = parseAmount(savingsText);
  const impact = parseAmount(impactText);

  const errors = useMemo(() => {
    const e: string[] = [];
    const t = target.trim();
    if (!t) e.push('Target resource ID is required.');
    else if (t.length > 2048) e.push('Target resource ID must be at most 2048 characters.');
    if (current.error) e.push(current.error);
    if (proposed.error) e.push(proposed.error);
    if (savings === undefined || savings < 0) e.push('Estimated monthly savings must be a number ≥ 0.');
    if (impact !== undefined && impact < 0) e.push('Monthly impact must be a number ≥ 0.');
    const env = environment.trim();
    if (!env || env.length > 64) e.push('Environment must be 1–64 characters.');
    if (!source.trim()) e.push('Savings source is required (backend rejects empty provenance).');
    return e;
  }, [target, current.error, proposed.error, savings, impact, environment, source]);

  const onTypeChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const next = event.target.value as ActionType;
    setType(next);
    setCurrentText(pretty(TEMPLATES[next].current));
    setProposedText(pretty(TEMPLATES[next].proposed));
  };

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setTouched(true);
    setSubmitError(null);
    if (errors.length) return;

    const provenance: Record<string, unknown> = {
      source: source.trim(),
      estimator: 'action_center_form',
      as_of: new Date().toISOString(),
    };
    if (assumptions.trim()) provenance.assumptions = assumptions.trim();
    if (demoMode) provenance.simulated = true;

    const body: ActionProposalCreate = {
      type,
      target_resource_id: target.trim(),
      current: current.value ?? {},
      proposed: proposed.value ?? {},
      estimated_savings: { monthly_usd: savings ?? 0, currency: 'USD', provenance },
      monthly_impact_usd: impact ?? savings ?? 0,
      environment: environment.trim(),
      risk_level: risk,
    };

    setSubmitting(true);
    try {
      const created = await actionsApi.create(body);
      onCreated(created);
    } catch (err) {
      setSubmitError(errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <form className="panel-card action-create-card" onSubmit={(e) => void onSubmit(e)} noValidate>
      <div className="panel-list__row-head">
        <div>
          <div className="panel-list__row-title">New action proposal</div>
          <div className="panel-list__row-meta">
            Creates a <strong>proposed</strong> item only — it still needs approval before anything executes.
          </div>
        </div>
        {demoMode && <span className="action-sim-chip">Demo — simulated</span>}
      </div>

      <div className="action-create-grid">
        <label className="action-field">
          <span>Action type</span>
          <select value={type} onChange={onTypeChange} aria-label="Action type">
            {ACTION_TYPES.map((t) => (
              <option key={t} value={t}>
                {humanize(t)}
                {NON_EXECUTABLE_TYPES.has(t) ? ' (recommendation only)' : ''}
              </option>
            ))}
          </select>
        </label>
        <label className="action-field">
          <span>Risk level</span>
          <select value={risk} onChange={(e) => setRisk(e.target.value as CreateRiskLevel)} aria-label="Risk level">
            {RISK_LEVELS.map((r) => (
              <option key={r} value={r}>
                {humanize(r)}
              </option>
            ))}
          </select>
        </label>
        <label className="action-field action-field--wide">
          <span>Target resource ID *</span>
          <Input
            value={target}
            onChange={(_, d) => setTarget(d.value)}
            maxLength={2048}
            placeholder="/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Compute/virtualMachines/<vm>"
            aria-label="Target resource ID"
            required
          />
        </label>
        <label className="action-field">
          <span>Est. monthly savings (USD) *</span>
          <Input
            type="number"
            min={0}
            step="0.01"
            value={savingsText}
            onChange={(_, d) => setSavingsText(d.value)}
            aria-label="Estimated monthly savings in USD"
            required
          />
        </label>
        <label className="action-field">
          <span>Monthly impact (USD)</span>
          <Input
            type="number"
            min={0}
            step="0.01"
            value={impactText}
            onChange={(_, d) => setImpactText(d.value)}
            placeholder="Defaults to savings"
            aria-label="Monthly impact in USD"
          />
        </label>
        <label className="action-field">
          <span>Environment</span>
          <Input
            value={environment}
            onChange={(_, d) => setEnvironment(d.value)}
            maxLength={64}
            aria-label="Environment"
          />
        </label>
        <label className="action-field">
          <span>Savings source *</span>
          <Input value={source} onChange={(_, d) => setSource(d.value)} aria-label="Savings estimate source" />
        </label>
        <label className="action-field action-field--wide">
          <span>Assumptions</span>
          <Input
            value={assumptions}
            onChange={(_, d) => setAssumptions(d.value)}
            placeholder="e.g. 30-day avg CPU < 5%"
            aria-label="Savings assumptions"
          />
        </label>
        <label className="action-field">
          <span>Current (JSON)</span>
          <Textarea
            value={currentText}
            onChange={(_, d) => setCurrentText(d.value)}
            resize="vertical"
            aria-label="Current state JSON"
          />
        </label>
        <label className="action-field">
          <span>Proposed (JSON)</span>
          <Textarea
            value={proposedText}
            onChange={(_, d) => setProposedText(d.value)}
            resize="vertical"
            aria-label="Proposed state JSON"
          />
        </label>
      </div>

      {NON_EXECUTABLE_TYPES.has(type) && (
        <MessageBar intent="warning">
          <MessageBarBody>Buy reservation is recommendation-only: it can be approved but not executed.</MessageBarBody>
        </MessageBar>
      )}

      {touched && errors.length > 0 && (
        <MessageBar intent="error">
          <MessageBarBody>
            <MessageBarTitle>Fix before creating</MessageBarTitle>
            <ul className="action-reasons">
              {errors.map((e) => (
                <li key={e}>{e}</li>
              ))}
            </ul>
          </MessageBarBody>
        </MessageBar>
      )}

      {submitError && (
        <MessageBar intent="error">
          <MessageBarBody>
            <MessageBarTitle>Create failed</MessageBarTitle>
            {submitError}
          </MessageBarBody>
        </MessageBar>
      )}

      <div className="confirmation-footer action-detail-actions">
        <button
          type="button"
          className="confirmation-btn confirmation-reject"
          onClick={onCancel}
          disabled={submitting}
          aria-label="Cancel new proposal"
        >
          Cancel
        </button>
        <button
          type="submit"
          className="confirmation-btn confirmation-approve"
          disabled={submitting}
          aria-label="Create action proposal"
        >
          {submitting && <Spinner size="tiny" />}
          {submitting ? 'Creating...' : 'Create proposal'}
        </button>
      </div>
    </form>
  );
}
