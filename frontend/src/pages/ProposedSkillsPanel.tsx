import { useEffect, useId, useRef, useState } from 'react';
import {
  Button,
  Checkbox,
  Spinner,
  MessageBar,
  MessageBarBody,
  MessageBarTitle,
} from '@fluentui/react-components';
import {
  Archive24Regular,
  ArrowClockwise24Regular,
  CheckmarkCircle24Regular,
  Delete24Regular,
  Dismiss24Regular,
  Document24Regular,
  EditPerson24Regular,
  Share24Regular,
  Sparkle24Regular,
} from '@fluentui/react-icons';
import type { AxiosError } from 'axios';
import {
  hasProposalRevision,
  hasSkillRevision,
  skillFactoryApi,
  skillMutationOutcomeUnknown,
  type ActiveSkillEntry,
  type ProposalRevision,
  type ProposedSkillEntry,
  type SkillReviewList,
  type SkillRevision,
} from '../api/platformApi';
import { notifySkillDraftsChanged } from '../hooks/useSkillDraftCount';
import './Panels.css';

type Decision =
  | { action: 'share' | 'withdraw' | 'promote' | 'reject'; revision: ProposalRevision }
  | { action: 'retire'; revision: SkillRevision };

const actionLabels = {
  share: ['Share', 'Shared'],
  withdraw: ['Withdrawal', 'Withdrew'],
  promote: ['Promote', 'Promoted'],
  reject: ['Reject', 'Rejected'],
  retire: ['Retire', 'Retired'],
};

interface ReviewActions {
  onDecision: (decision: Decision) => void;
  canManage: boolean;
  busy: boolean;
}

function revisionKey(revision: SkillRevision) {
  const proposal = 'proposal_id' in revision ? revision.proposal_id : null;
  return JSON.stringify([revision.category, revision.skill_name, proposal, revision.etag]);
}

function requestError(err: unknown) {
  const error = err as AxiosError<{ detail?: string }>;
  const detail = error?.response?.data?.detail;
  return {
    status: error?.response?.status,
    message: typeof detail === 'string' && detail ? detail : error?.message || 'Unknown error',
  };
}

type WriteAction = 'author' | 'rewrite';
type WriteFeedback = { kind: 'success' | 'info' | 'warning' | 'error'; text: string; refresh: boolean };

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

function entryNames(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(item => {
    const name = asRecord(item)?.skill_name;
    return typeof name === 'string' && name.trim() ? [name.trim()] : [];
  });
}

function countText(count: number, singular: string) {
  return `${count} ${singular}${count === 1 ? '' : 's'}`;
}

function reportedDrafts(names: string[]) {
  if (names.length === 0) return '';
  const shown = names.slice(0, 3).join(', ');
  return `${countText(names.length, 'private draft')} reported${shown ? ` (${shown}${names.length > 3 ? ', …' : ''})` : ''}. `;
}

function writeLabel(action: WriteAction) {
  return action === 'author' ? 'Authoring' : 'Rewriting';
}

function successfulWrite(action: WriteAction, value: unknown): WriteFeedback {
  const result = asRecord(value) ?? {};
  const resultKey = action === 'author' ? 'authored' : 'rewritten';
  const names = [...new Set(entryNames(result[resultKey]))];
  if (result.success === true && typeof result.skill_name === 'string' && result.skill_name.trim()) {
    const skillName = result.skill_name.trim();
    if (!names.includes(skillName)) names.push(skillName);
  }
  const skipped = Array.isArray(result.skipped) ? result.skipped.length : 0;
  const errors = Array.isArray(result.errors) ? result.errors.length : 0;
  const considered = typeof result.considered === 'number' && Number.isFinite(result.considered)
    ? result.considered
    : undefined;

  if (result.outcome === 'unknown') {
    return {
      kind: 'warning',
      text: `${writeLabel(action)} outcome unknown. ${reportedDrafts(names)}Some drafts may have been created. Review the refreshed private proposals before retrying.`,
      refresh: true,
    };
  }
  if (result.outcome === 'partial' || errors > 0) {
    const failureCount = errors ? `${countText(errors, 'operation')} failed` : 'Some operations failed';
    return {
      kind: 'warning',
      text: `${writeLabel(action)} partially completed. ${reportedDrafts(names)}${failureCount}${action === 'rewrite' ? `; ${countText(skipped, 'skill')} skipped` : ''}. Review the refreshed private proposals before retrying.`,
      refresh: true,
    };
  }
  if (result.outcome === 'unavailable') {
    return {
      kind: 'error',
      text: `${writeLabel(action)} unavailable. ${reportedDrafts(names)}Review private proposals before retrying.`,
      refresh: true,
    };
  }
  if (result.success === false) {
    return {
      kind: names.length ? 'warning' : 'error',
      text: `${writeLabel(action)} did not complete. ${reportedDrafts(names)}Review private proposals before trying again.`,
      refresh: true,
    };
  }

  if (action === 'author') {
    return {
      kind: names.length ? 'success' : 'info',
      text: names.length
        ? `Created ${countText(names.length, 'private draft')}: ${names.slice(0, 3).join(', ')}${names.length > 3 ? ', …' : ''}. Review the private draft before sharing it.`
        : 'No private draft was reported. Review existing private proposals or try again after another reusable workflow is observed.',
      refresh: true,
    };
  }
  return {
    kind: names.length ? 'success' : 'info',
    text: `${considered === undefined ? 'Rewrite finished' : `Considered ${countText(considered, 'skill')}`}: ${countText(names.length, 'private draft')} created; ${countText(skipped, 'skill')} skipped.`,
    refresh: true,
  };
}

function failedWrite(action: WriteAction, error: unknown): WriteFeedback {
  const response = (error as AxiosError<{ detail?: unknown }>)?.response;
  const status = response?.status;
  const detail = asRecord(response?.data?.detail);
  const label = writeLabel(action);
  const resultKey = action === 'author' ? 'authored' : 'rewritten';
  const names = entryNames(detail?.[resultKey]);
  const errors = Array.isArray(detail?.errors) ? detail.errors.length : 0;
  const summary = reportedDrafts(names);
  const partialTail = errors ? `${countText(errors, 'operation')} reported an issue. ` : '';

  if (detail?.code === 'outcome_unknown' || detail?.outcome === 'unknown') {
    return {
      kind: 'warning',
      text: `${label} outcome unknown. ${summary}${partialTail}Some drafts may have been created. Review refreshed private proposals before retrying.`,
      refresh: true,
    };
  }
  if (detail?.outcome === 'partial') {
    return {
      kind: 'warning',
      text: `${label} partially completed. ${summary}${partialTail}Review refreshed private proposals before retrying.`,
      refresh: true,
    };
  }
  if (detail?.outcome === 'unavailable') {
    return {
      kind: 'error',
      text: `${label} unavailable. ${summary || 'No drafts were reported. '}${partialTail}Review private proposals before retrying.`,
      refresh: true,
    };
  }
  if (status === 401 || status === 403) {
    return { kind: 'error', text: 'Access denied. Check your permissions, then refresh.', refresh: false };
  }
  if (status === 400 && action === 'author') {
    return {
      kind: 'info',
      text: 'No new qualifying proposal is available to author yet. Review existing private proposals or try again after another reusable workflow is observed.',
      refresh: false,
    };
  }
  if (skillMutationOutcomeUnknown(error)) {
    return {
      kind: 'warning',
      text: `${label} outcome could not be confirmed. Review refreshed private proposals before retrying.`,
      refresh: true,
    };
  }
  return { kind: 'error', text: `${label} failed. Review private proposals and try again if appropriate.`, refresh: false };
}

function reviewError(status?: number) {
  if (status === 401 || status === 403) return 'Access denied. Check your permissions, then refresh.';
  if (status === 409) return 'This revision changed or is no longer available. Review the latest version before deciding again.';
}

function readOnlyReason(list: SkillReviewList) {
  if (list.admins_configured === false) {
    return 'SKILL_ADMINS is empty. Nobody can promote, reject or retire skills until an administrator is configured.';
  }
  if (list.admins_configured !== true || typeof list.can_manage !== 'boolean') {
    return 'Skill administrator permissions are unavailable. Promotion, rejection and retirement are disabled.';
  }
  if (!list.can_manage) return 'Only skill administrators can promote, reject or retire skills.';
}

// ---------------------------------------------------------------------------
// Row components
// ---------------------------------------------------------------------------

function hasText(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

function proposalPermissions(entry: ProposedSkillEntry, canManage: boolean) {
  const shared = entry.private_draft === false && canManage;
  return {
    share: entry.private_draft === true && entry.can_share === true && (
      (entry.action === 'create' && entry.base_hash == null && entry.base_content == null)
      || (entry.action === 'update' && hasText(entry.base_hash) && hasText(entry.base_content) && hasText(entry.diff))
    ),
    withdraw: entry.private_draft === true && entry.can_withdraw === true,
    promote: shared,
    reject: shared,
  };
}

function ReviewText({ label, text }: { label: string; text: string }) {
  return <pre className="skill-draft" role="region" aria-label={label} tabIndex={0}>{text}</pre>;
}

function ProposedRow({
  entry,
  onDecision,
  canManage,
  busy,
}: ReviewActions & { entry: ProposedSkillEntry }) {
  const [reviewed, setReviewed] = useState(false);
  const [withdrawing, setWithdrawing] = useState<ProposalRevision | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const promptId = useId();
  const { skill_name, category, proposal_id, etag } = entry;
  const revision = { skill_name, category, proposal_id, etag };
  const created = entry.created_at ? new Date(entry.created_at) : null;
  const update = entry.action === 'update';
  const privateDraft = entry.private_draft === true;
  const { share: canShare, withdraw: canWithdraw, promote: canPromote, reject: canReject } = proposalPermissions(entry, canManage);
  const complete = entry.action === 'create' || (
    update && hasText(entry.base_content) && hasText(entry.base_hash) && hasText(entry.diff)
  );
  const hasPreview = hasText(entry.content) && hasProposalRevision(revision);
  const canReview = (privateDraft || complete) && hasPreview;

  return (
    <div className="panel-list__row" role="group" aria-label={`${category} / ${skill_name}`}>
      <div className="panel-list__row-head">
        <div className="panel-list__row-title">
          <Document24Regular style={{ verticalAlign: 'middle', marginRight: 6 }} />
          {category} / <strong>{skill_name}</strong>
        </div>
        <span className="panel-list__row-body">
          <strong>Created:</strong>{' '}
          {created && !Number.isNaN(created.getTime())
            ? <time dateTime={entry.created_at ?? undefined}>{created.toLocaleString()}</time>
            : 'Unknown'}
        </span>
      </div>
      {privateDraft && (
        <MessageBar intent="warning">
          <MessageBarBody>
            <MessageBarTitle>Private draft. Only you can see it.</MessageBarTitle>{' '}
            {canShare
              ? 'Sharing makes the exact text and reason below visible to everyone in your tenant for review. Check for secrets and private details first. Sharing does not activate the skill.'
              : 'This draft cannot be shared. Submit a new proposal for the update.'}
          </MessageBarBody>
        </MessageBar>
      )}
      <div className="panel-list__row-body">
        <strong>Reason:</strong> {entry.reason || 'Not provided'}
      </div>
      {hasText(entry.content) && (
        <>
          <strong>{privateDraft ? 'Private draft preview' : update ? 'Proposed update' : 'Proposed text'}</strong>
          <ReviewText label={`Draft for ${skill_name}`} text={entry.content} />
        </>
      )}
      {update && hasText(entry.diff) && (
        <>
          <strong>Update diff (- removed, + added)</strong>
          <ReviewText label={`Update diff for ${skill_name}`} text={entry.diff} />
        </>
      )}
      {update && hasText(entry.base_content) && (
        <details className="skill-base">
          <summary>Original text</summary>
          <div className="panel-list__row-body">Base hash: {entry.base_hash || 'Unavailable'}</div>
          <ReviewText label={`Original text for ${skill_name}`} text={entry.base_content} />
        </details>
      )}
      {(!canReview || typeof entry.private_draft !== 'boolean') && (
        <MessageBar intent="warning">
          <MessageBarBody>Draft, visibility, revision or update details unavailable. Refresh before reviewing.</MessageBarBody>
        </MessageBar>
      )}
      {!withdrawing && (canShare || canPromote) && (
        <Checkbox
          label={canShare
            ? 'I checked the draft and reason for private details and agree to share them with my tenant.'
            : 'I reviewed this draft and checked it for private details.'}
          checked={reviewed}
          disabled={busy || !canReview}
          onChange={(_, data) => setReviewed(data.checked === true)}
        />
      )}
      {withdrawing && (
        <div className="panel-list__row-body" id={promptId} role="status">
          Permanently delete your private draft <strong>{category} / {skill_name}</strong>?
          <div>Draft revision: <code>{withdrawing.etag}</code></div>
          This cannot be undone. Shared proposals and active skills are unchanged.
        </div>
      )}
      {(canShare || canWithdraw || canReject) && (
        <div className="panel-list__row-actions skill-decisions" onKeyDown={event => {
          if (event.key === 'Escape' && withdrawing && !busy) {
            setWithdrawing(null);
            trigger.current?.focus();
          }
        }}>
          {canWithdraw && (
            <Button
              ref={trigger}
              icon={withdrawing ? <Dismiss24Regular /> : <Delete24Regular />}
              disabled={busy || !canReview}
              aria-expanded={!!withdrawing}
              onClick={() => {
                setReviewed(false);
                setWithdrawing(withdrawing ? null : revision);
              }}
            >
              {withdrawing ? 'Cancel' : 'Withdraw draft'}
            </Button>
          )}
          {canWithdraw && withdrawing && (
            <Button
              icon={<Delete24Regular />}
              aria-describedby={promptId}
              disabled={busy || !canReview}
              onClick={() => onDecision({ action: 'withdraw', revision: withdrawing })}
            >
              Confirm withdrawal
            </Button>
          )}
          {!withdrawing && (canShare || canPromote) && (
            <Button
              appearance="primary"
              icon={canShare ? <Share24Regular /> : <CheckmarkCircle24Regular />}
              disabled={busy || !canReview || !reviewed}
              onClick={() => onDecision({ action: canShare ? 'share' : 'promote', revision })}
            >
              {canShare ? 'Share with tenant' : 'Promote'}
            </Button>
          )}
          {canReject && (
            <Button
              appearance="subtle"
              icon={<Dismiss24Regular />}
              disabled={busy || !canReview}
              onClick={() => onDecision({ action: 'reject', revision })}
            >
              Reject
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

function ActiveRow({ entry, onDecision, canManage, busy }: ReviewActions & { entry: ActiveSkillEntry }) {
  const { skill_name, category, etag, approved_updates, builtin_override } = entry;
  const [reviewed, setReviewed] = useState<SkillRevision | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const promptId = useId();
  const valid = hasSkillRevision(entry) && typeof builtin_override === 'boolean';

  return (
    <div className="panel-list__row" role="group" aria-label={`Active: ${category} / ${skill_name}`}>
      <div className="panel-list__row-head">
        <div className="panel-list__row-title">{category} / <strong>{skill_name}</strong></div>
        <span className="panel-list__row-body">Approved updates: {approved_updates}</span>
      </div>
      {builtin_override === true && <strong>Built-in override</strong>}
      {canManage && (
        <>
          {!valid && <div role="alert">Active revision or override status unavailable. Refresh before retiring.</div>}
          {reviewed && (
            <div className="panel-list__row-body" id={promptId} role="status">
              Retire <strong>{category} / {skill_name}</strong> for everyone in this tenant?
              <div>Active revision: <code>{reviewed.etag}</code></div>
              {builtin_override
                ? `Retiring this override restores the built-in version of ${skill_name}.`
                : `Retiring ${skill_name} removes it from the tenant catalog.`}
            </div>
          )}
          <div className="panel-list__row-actions skill-decisions" onKeyDown={event => {
            if (event.key === 'Escape' && reviewed && !busy) {
              setReviewed(null);
              trigger.current?.focus();
            }
          }}>
            <Button
              ref={trigger}
              icon={reviewed ? <Dismiss24Regular /> : <Archive24Regular />}
              disabled={busy || !valid}
              aria-expanded={!!reviewed}
              onClick={() => setReviewed(reviewed ? null : { skill_name, category, etag })}
            >
              {reviewed ? 'Cancel' : 'Retire'}
            </Button>
            {reviewed && (
              <Button
                icon={<Archive24Regular />}
                aria-describedby={promptId}
                disabled={busy}
                onClick={() => onDecision({ action: 'retire', revision: reviewed })}
              >
                Confirm retirement
              </Button>
            )}
          </div>
        </>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main panel
// ---------------------------------------------------------------------------

export default function ProposedSkillsPanel() {
  const [list, setList] = useState<SkillReviewList | null>(null);
  const items = list?.proposed ?? [];
  const active = list?.active ?? [];
  const readOnly = list && readOnlyReason(list);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notAvailable, setNotAvailable] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const submitting = useRef(false);
  const [writeBusy, setWriteBusy] = useState<WriteAction | null>(null);
  const writePending = useRef(false);
  const [submitted, setSubmitted] = useState<ReadonlySet<string>>(() => new Set());
  const [reviewRound, setReviewRound] = useState(0);
  const [lastAction, setLastAction] =
    useState<{ kind: 'success' | 'info' | 'warning' | 'error'; text: string } | null>(null);

  function refresh() {
    setLoading(true);
    setError(null);
    setNotAvailable(false);
    setList(null);
    setReviewRound(round => round + 1);
  }

  useEffect(() => {
    let current = true;
    async function load() {
      try {
        const result = await skillFactoryApi.listProposed();
        if (current) {
          setList(result);
          notifySkillDraftsChanged();
        }
      } catch (err) {
        if (!current) return;
        const { status, message } = requestError(err);
        if (status === 404) setNotAvailable(true);
        else setError(reviewError(status) ?? `Failed to load proposed skills: ${message}`);
      } finally {
        if (current) setLoading(false);
      }
    }
    void load();
    return () => { current = false; };
  }, [reviewRound]);

  async function handleDecision({ action, revision }: Decision) {
    const key = revisionKey(revision);
    if (!list || submitting.current || writePending.current || submitted.has(key)) return;
    if (action === 'retire') {
      if (readOnly) return;
    } else {
      const entry = items.find(item => revisionKey(item) === key);
      if (!entry || !proposalPermissions(entry, !readOnly)[action]) return;
    }
    submitting.current = true;
    setSubmitted(previous => new Set(previous).add(key));
    setActionBusy(true);
    setLastAction(null);
    const [label, past] = actionLabels[action];
    try {
      const result = action === 'withdraw'
        ? await skillFactoryApi.withdraw({ ...revision, confirm_withdraw: true })
        : action === 'share'
          ? await skillFactoryApi.share({ ...revision, confirm_share: true })
          : action === 'retire'
            ? await skillFactoryApi.retire(revision)
            : await skillFactoryApi[action](revision);
      if (result?.success !== true) throw new Error('Unconfirmed skill decision');
      setLastAction({
        kind: action === 'promote' ? 'success' : 'info',
        text: action === 'share' ? `Shared ${revision.skill_name} with your tenant for review.` : `${past} ${revision.skill_name}.`,
      });
      refresh();
    } catch (err) {
      const { status, message } = requestError(err);
      const invalidated = reviewError(status);
      if (skillMutationOutcomeUnknown(err)) {
        setLastAction({
          kind: 'warning',
          text: `${label} outcome unknown. The change may have been applied. Review the refreshed list before deciding again.`,
        });
        refresh();
      } else if (status === 409) {
        setLastAction({ kind: 'warning', text: `Your decision was not applied. ${invalidated}` });
        refresh();
      } else {
        setList(null);
        setError(invalidated ? `Your decision was not applied. ${invalidated}` : `${label} failed: ${message}`);
      }
    } finally {
      submitting.current = false;
      setActionBusy(false);
    }
  }

  function reviewActions(entry: SkillRevision): ReviewActions {
    return {
      busy: actionBusy || writeBusy !== null || submitted.has(revisionKey(entry)),
      canManage: !readOnly,
      onDecision: handleDecision,
    };
  }

  async function runWrite(action: WriteAction) {
    if (loading || error || notAvailable || actionBusy || submitting.current || writePending.current) return;
    writePending.current = true;
    setWriteBusy(action);
    setLastAction(null);
    try {
      const result = action === 'author'
        ? await skillFactoryApi.authorLatest()
        : await skillFactoryApi.rewriteUnderperforming();
      const feedback = successfulWrite(action, result);
      setLastAction({ kind: feedback.kind, text: feedback.text });
      if (feedback.refresh) refresh();
    } catch (err) {
      const feedback = failedWrite(action, err);
      setLastAction({ kind: feedback.kind, text: feedback.text });
      if (feedback.refresh) refresh();
    } finally {
      writePending.current = false;
      setWriteBusy(null);
    }
  }

  // ---------------------------------------------------------------------
  // Render
  // ---------------------------------------------------------------------

  return (
    <div className="panel-page skill-review">
      <div className="panel-header panel-header--inline">
        <div>
          <h1>Proposed Skills</h1>
          <p>Each action can create up to five AI-authored private drafts. Drafts stay private until you share them. Check for customer names, subscription IDs and other private details. Review before sharing.</p>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'flex-end', gap: 8 }}>
          <Button
            icon={<Sparkle24Regular />}
            onClick={() => void runWrite('author')}
            disabled={loading || !!error || notAvailable || actionBusy || writeBusy !== null}
          >
            {writeBusy === 'author' ? 'Authoring…' : 'Author proposals (up to 5)'}
          </Button>
          <Button
            icon={<EditPerson24Regular />}
            onClick={() => void runWrite('rewrite')}
            disabled={loading || !!error || notAvailable || actionBusy || writeBusy !== null}
          >
            {writeBusy === 'rewrite' ? 'Rewriting…' : 'Rewrite underperforming (up to 5)'}
          </Button>
          <Button
            icon={<ArrowClockwise24Regular />}
            onClick={() => { setLastAction(null); refresh(); }}
            disabled={loading || actionBusy || writeBusy !== null}
          >
            Refresh
          </Button>
        </div>
      </div>

      {lastAction && (
        <MessageBar
          intent={lastAction.kind}
          role={lastAction.kind === 'warning' || lastAction.kind === 'error' ? 'alert' : 'status'}
        >
          <MessageBarBody>{lastAction.text}</MessageBarBody>
        </MessageBar>
      )}

      {notAvailable ? (
        <MessageBar intent="warning" style={{ marginBottom: 12 }}>
          <MessageBarBody>
            <MessageBarTitle>Proposed Skills is not available on this backend.</MessageBarTitle>
          </MessageBarBody>
        </MessageBar>
      ) : loading ? (
        <div className="panel-empty">
          <Spinner label="Loading proposed skills…" />
        </div>
      ) : error ? (
        <MessageBar intent="error">
          <MessageBarBody>
            <MessageBarTitle>Error</MessageBarTitle> {error}
          </MessageBarBody>
        </MessageBar>
      ) : (
        <>
          {readOnly && (
            <MessageBar intent="info">
              <MessageBarBody>{readOnly}</MessageBarBody>
            </MessageBar>
          )}
          <h2 className="skill-review-heading">Pending proposals ({items.length})</h2>
          {items.length === 0 ? (
            <div className="panel-list__row-body">No proposed skills awaiting review.</div>
          ) : (
            <div className="panel-list">
              {items.map((entry) => (
                <ProposedRow key={revisionKey(entry)} entry={entry} {...reviewActions(entry)} />
              ))}
            </div>
          )}
          <h2 className="skill-review-heading">Active skills ({active.length})</h2>
          {active.length === 0 ? (
            <div className="panel-list__row-body">No active tenant skills.</div>
          ) : (
            <div className="panel-list">
              {active.map(entry => (
                <ActiveRow key={revisionKey(entry)} entry={entry} {...reviewActions(entry)} />
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}
