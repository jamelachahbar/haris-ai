import { useState, type FormEvent } from 'react';
import { Input, MessageBar, MessageBarBody, MessageBarTitle, Spinner } from '@fluentui/react-components';
import { actionErrorMessage, actionsApi, existingReplacementId, type ActionProposal } from '../api/harnessApi';
import { buildTagReplacement, buildVmSizeReplacement, type TagRow } from '../utils/actionRecovery';

interface PayloadRecoveryFormProps {
  source: ActionProposal;
  onReplaced: (replacement: ActionProposal) => void;
  onExistingReplacement: (replacementId: string) => void;
}

const EMPTY_ROW: TagRow = { key: '', value: '' };

/**
 * Creates a NEW proposal that supersedes a stored proposal whose payload cannot
 * execute. Values come only from what the user types here; nothing is inferred
 * from the original description. The replacement needs its own approval.
 */
export default function PayloadRecoveryForm({ source, onReplaced, onExistingReplacement }: PayloadRecoveryFormProps) {
  const isTag = source.type === 'set_tag';
  const [rows, setRows] = useState<TagRow[]>([{ ...EMPTY_ROW }]);
  const [vmSize, setVmSize] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const updateRow = (index: number, patch: Partial<TagRow>) => {
    setRows((current) => current.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  };

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const built = isTag ? buildTagReplacement(rows) : buildVmSizeReplacement(vmSize);
    if (built.error !== undefined) {
      setError(built.error);
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      onReplaced(await actionsApi.replace(source.id, built.proposed));
    } catch (err) {
      const existing = existingReplacementId(err);
      if (existing) onExistingReplacement(existing);
      else setError(actionErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <form className="action-recovery-form" onSubmit={(e) => void onSubmit(e)} noValidate>
      <div className="params-label">Create corrected proposal</div>
      <p className="panel-list__row-body">
        Enter the exact values to apply. A new proposal is created for the same target and must be approved again;
        this stored proposal stays unchanged and cannot execute.
      </p>

      {isTag ? (
        <div className="action-recovery-rows">
          {rows.map((row, index) => (
            <div className="action-recovery-row" key={index}>
              <label className="action-field">
                <span>Tag name</span>
                <Input
                  value={row.key}
                  onChange={(_, d) => updateRow(index, { key: d.value })}
                  maxLength={512}
                  aria-label={`Tag name ${index + 1}`}
                />
              </label>
              <label className="action-field">
                <span>Tag value</span>
                <Input
                  value={row.value}
                  onChange={(_, d) => updateRow(index, { value: d.value })}
                  maxLength={256}
                  aria-label={`Tag value ${index + 1}`}
                />
              </label>
              <button
                type="button"
                className="inline-btn inline-reject"
                onClick={() => setRows((current) => current.filter((_, i) => i !== index))}
                disabled={rows.length === 1 || submitting}
                aria-label={`Remove tag ${index + 1}`}
              >
                Remove
              </button>
            </div>
          ))}
          <button
            type="button"
            className="inline-btn"
            onClick={() => setRows((current) => [...current, { ...EMPTY_ROW }])}
            disabled={rows.length >= 50 || submitting}
          >
            Add tag
          </button>
        </div>
      ) : (
        <label className="action-field">
          <span>Target VM size</span>
          <Input
            value={vmSize}
            onChange={(_, d) => setVmSize(d.value)}
            placeholder="Standard_D2s_v5"
            aria-label="Target VM size"
          />
        </label>
      )}

      {error && (
        <MessageBar intent="error">
          <MessageBarBody>
            <MessageBarTitle>Cannot create corrected proposal</MessageBarTitle>
            {error}
          </MessageBarBody>
        </MessageBar>
      )}

      <div className="confirmation-footer action-detail-actions">
        <button type="submit" className="confirmation-btn confirmation-approve" disabled={submitting}>
          {submitting && <Spinner size="tiny" />}
          {submitting ? 'Creating...' : 'Create corrected proposal'}
        </button>
      </div>
    </form>
  );
}
