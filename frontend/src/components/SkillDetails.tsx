import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Button, DrawerBody, DrawerHeader, DrawerHeaderTitle, OverlayDrawer, Spinner,
} from '@fluentui/react-components';
import {
  Dismiss20Regular, ErrorCircle16Regular, LockClosed16Regular, Sparkle16Regular,
} from '@fluentui/react-icons';
import type { AxiosError } from 'axios';
import { skillEvalApi, type SkillCheck, type SkillImprovement, type SkillScore } from '../api/platformApi';
import { countOf, formatDay, problemText, skillTitle, statusReason } from '../utils/skillDisplay';
import { SkillCheckResult, SkillCheckTotals, SkillIcon, SkillRatings, SkillStatusBadge } from './SkillParts';

export interface SkillProposal extends SkillImprovement {
  id: number;
  state: 'editing' | 'submitting' | 'failed' | 'submitted';
  problem?: string;
}

type Draft = Pick<SkillImprovement, 'change' | 'reason'>;

interface DetailsProps {
  score: SkillScore;
  focusProblems: boolean;
  canManage: boolean;
  canImprove: boolean;
  proposal: SkillProposal | null;
  onPropose: (draft: Draft) => void;
  onCancel: () => void;
  onSubmit: (request: SkillImprovement) => void;
  onDenied: () => void;
}

function ImprovementForm({ proposal, onCancel, onSubmit }: Pick<DetailsProps, 'onCancel' | 'onSubmit'> & {
  proposal: SkillProposal;
}) {
  const [change, setChange] = useState(proposal.change);
  const [reason, setReason] = useState(proposal.reason);
  const submitting = proposal.state === 'submitting';
  const valid = change.trim() && reason.trim() && change.length <= 4000 && reason.length <= 1000;
  return (
    <form className="skill-improvement" aria-labelledby="improvement-heading" aria-describedby="improvement-privacy"
      onKeyDown={event => {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        if (!submitting) onCancel();
      }}
      onSubmit={event => {
        event.preventDefault();
        if (valid && !submitting) {
          onSubmit({ skill_name: proposal.skill_name, change: change.trim(), reason: reason.trim() });
        }
      }}>
      <h3 id="improvement-heading">Propose improvement</h3>
      <label>What should change?
        <textarea autoFocus required maxLength={4000} rows={4} disabled={submitting} defaultValue={proposal.change}
          onInput={event => setChange(event.currentTarget.value)} />
      </label>
      <small className="skill-field-count">{change.length.toLocaleString()} / {(4000).toLocaleString()}</small>
      <label>Why?
        <textarea required maxLength={1000} rows={3} disabled={submitting} defaultValue={proposal.reason}
          onInput={event => setReason(event.currentTarget.value)} />
      </label>
      <small className="skill-field-count">{reason.length.toLocaleString()} / {(1000).toLocaleString()}</small>
      <p id="improvement-privacy" className="skill-privacy">
        <LockClosed16Regular aria-hidden />
        <span>
          Your draft stays private until you share it. Leave out names, IDs, amounts, dates, chat quotes and secrets.
          The skill does not change until an admin approves it.
        </span>
      </p>
      {proposal.state === 'failed' && (
        <p role="alert" className="skill-text-problem">
          {proposal.problem ?? 'Draft not accepted. Check both fields before trying again.'}
        </p>
      )}
      {submitting && <p role="status"><small>This can take a few minutes for a long skill.</small></p>}
      <div className="skill-improvement-actions">
        <Button type="submit" appearance="primary" disabled={!valid || submitting}>
          {submitting ? 'Creating draft...' : 'Create draft'}
        </Button>
        <Button type="button" disabled={submitting} onClick={onCancel}>Cancel</Button>
      </div>
    </form>
  );
}

function SkillDetails({
  score, focusProblems, canManage, canImprove, proposal, onPropose, onCancel, onSubmit, onDenied,
}: DetailsProps) {
  const { skill_name, ai_checks } = score;
  const checked = ai_checks.followed + ai_checks.problem + ai_checks.not_needed > 0;
  const [checks, setChecks] = useState<SkillCheck[]>([]);
  const [status, setStatus] = useState<'loading' | 'ready' | 'error' | 'gone'>(checked ? 'loading' : 'ready');
  const [attempt, setAttempt] = useState(0);
  const problemsRef = useRef<HTMLElement>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!checked) return;
    let current = true;
    skillEvalApi.checks(skill_name).then(result => {
      if (!current) return;
      setChecks(result.checks);
      setStatus('ready');
    }).catch(error => {
      if (!current) return;
      const code = (error as AxiosError)?.response?.status;
      if (code === 401 || code === 403) onDenied();
      else setStatus(code === 404 ? 'gone' : 'error');
    });
    return () => { current = false; };
  }, [attempt, checked, onDenied, skill_name]);

  useEffect(() => {
    if (focusProblems) problemsRef.current?.scrollIntoView({ block: 'start' });
  }, [focusProblems, status]);

  const problems = checks.filter(check => check.result === 'problem');
  const submitting = proposal?.state === 'submitting';
  const submitted = proposal?.state === 'submitted';
  const reviewLink = useRef<HTMLAnchorElement>(null);

  useEffect(() => {
    if (submitted) reviewLink.current?.focus();
  }, [submitted]);

  function proposeButton(draft: Draft, step?: string | null) {
    return canManage && (
      <Button size="small" icon={<Sparkle16Regular />} disabled={!canImprove || submitting}
        aria-label={step ? `Propose improvement for ${step}` : undefined}
        onClick={event => {
          trigger.current = event.currentTarget;
          onPropose(draft);
        }}>
        Propose improvement
      </Button>
    );
  }

  const checksState = status === 'loading' ? <Spinner size="tiny" label="Loading check results..." />
    : status === 'gone' ? <p role="alert">This skill is no longer in the list. Close this panel and refresh.</p>
      : status === 'error' && (
        <p role="alert">
          Could not load the check results.{' '}
          <Button size="small" onClick={() => { setStatus('loading'); setAttempt(value => value + 1); }}>
            Try again
          </Button>
        </p>
      );

  return (
    <>
      <div className="skill-detail-heading">
        <div className="skill-badges">
          <SkillStatusBadge score={score} />
          <span className="skill-type">{score.builtin ? 'Built-in' : 'Team skill'}</span>
        </div>
        <p>{score.description}</p>
      </div>

      <section className="skill-why" aria-labelledby="skill-why">
        <h3 id="skill-why">Why this status</h3>
        <p>{statusReason(score)}</p>
      </section>

      {ai_checks.problem > 0 && (
        <section ref={problemsRef} aria-labelledby="skill-problems">
          <h3 id="skill-problems">Problems <span className="skill-count skill-tone-problem">{ai_checks.problem}</span></h3>
          {checksState}
          {status === 'ready' && (
            <>
              <ul className="skill-problems">
                {problems.map((check, index) => (
                  <li key={index}>
                    <strong><ErrorCircle16Regular aria-hidden />{problemText(check.kind)}</strong>
                    {check.step && <code>{check.step}</code>}
                    <small><time dateTime={check.checked_on}>{formatDay(check.checked_on)}</time></small>
                    {check.step_available === false && (
                      <p><strong>Likely reason</strong> This tool is not connected in your environment.</p>
                    )}
                    {proposeButton({
                      change: check.step ? `Review and update the ${check.step} step in this skill.` : '',
                      reason: problemText(check.kind),
                    }, check.step)}
                  </li>
                ))}
              </ul>
              {problems.length < ai_checks.problem && (
                <p><small>Only the {countOf(checks.length, 'latest check')} can be shown in detail.</small></p>
              )}
            </>
          )}
        </section>
      )}

      {canManage && proposal && (submitted ? (
        <div role="status" className="skill-improvement">
          <strong>Draft created. The skill has not changed.</strong>
          <Link to="/proposed-skills" ref={reviewLink}>Review it in Proposed skills</Link>
        </div>
      ) : (
        <ImprovementForm key={proposal.id} proposal={proposal} onSubmit={onSubmit}
          onCancel={() => { onCancel(); trigger.current?.focus(); }} />
      ))}

      <section aria-labelledby="skill-ratings">
        <h3 id="skill-ratings">Ratings</h3>
        <SkillRatings score={score} />
        {score.up + score.down === 0 && <p>Only ratings on answers that used this skill count.</p>}
      </section>

      <section aria-labelledby="skill-checks">
        <h3 id="skill-checks">Automatic checks</h3>
        <p><small>AI-generated &middot; Current version only</small></p>
        <SkillCheckTotals checks={ai_checks} />
        {!checked && <p>After a chat, Haris compares what it did with what the skill says. No results yet.</p>}
        {!ai_checks.problem && checksState}
        {checks.length > 0 && (
          <ul className="skill-recent-checks" aria-label="Latest automatic checks">
            {checks.map((check, index) => (
              <li key={index}>
                <div>
                  <SkillCheckResult result={check.result} />
                  {check.result === 'not_needed' && <small>Haris opened this skill but did not need it.</small>}
                  {check.result === 'followed' && check.step_available === false && (
                    <small><code>{check.step}</code> is not connected here, so that step was skipped.</small>
                  )}
                </div>
                <small><time dateTime={check.checked_on}>{formatDay(check.checked_on)}</time></small>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section aria-labelledby="skill-history">
        <h3 id="skill-history">History</h3>
        <dl className="skill-history">
          <div><dt>Approved updates</dt><dd>{score.approved_updates}</dd></div>
          <div><dt>Last used</dt><dd>{score.last_used ? formatDay(score.last_used) : 'Not used yet'}</dd></div>
        </dl>
        <div className="skill-improvement-actions">
          {proposeButton({ change: '', reason: '' })}
          <Link to="/proposed-skills">Proposed skills</Link>
        </div>
      </section>
    </>
  );
}

export default function SkillDetailsDrawer({ open, score, version, onClose, ...details }: Omit<DetailsProps, 'score'> & {
  open: boolean;
  score: SkillScore | undefined;
  version: number;
  onClose: () => void;
}) {
  const { proposal } = details;
  const submitting = proposal?.state === 'submitting';
  const editing = proposal !== null && proposal.state !== 'submitted';
  return (
    <OverlayDrawer open={open} position="end" className="skill-drawer"
      onOpenChange={(_, data) => {
        // A stray click beside the panel must not throw away a half-written proposal.
        if (!data.open && !submitting && !(editing && data.type === 'backdropClick')) onClose();
      }}>
      <DrawerHeader>
        <DrawerHeaderTitle action={
          <Button appearance="subtle" aria-label="Close skill details" icon={<Dismiss20Regular />}
            disabled={submitting} onClick={onClose} />
        }>
          {score && <><SkillIcon name={score.skill_name} />{skillTitle(score.skill_name)}</>}
        </DrawerHeaderTitle>
      </DrawerHeader>
      <DrawerBody>
        {score && <SkillDetails key={`${score.skill_name}:${version}`} score={score} {...details} />}
      </DrawerBody>
    </OverlayDrawer>
  );
}
