import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { Button, Checkbox, SearchBox, Select, useRestoreFocusTarget } from '@fluentui/react-components';
import {
  ArrowClockwise20Regular, Chat20Regular, CheckmarkCircle20Regular, ChevronDown16Regular, ChevronRight16Regular,
  ErrorCircle16Regular, ErrorCircle20Regular, Grid20Regular, Info16Regular, LockClosed24Regular,
  ShieldCheckmark16Regular, Sparkle24Regular, SubtractCircle20Regular, Trophy20Regular,
} from '@fluentui/react-icons';
import type { AxiosError } from 'axios';
import {
  skillEvalApi, skillMutationOutcomeUnknown, type SkillImprovement, type SkillScore, type SkillScoreboard,
} from '../api/platformApi';
import SkillDetailsDrawer, { type SkillProposal } from '../components/SkillDetails';
import { SkillCheckCounts, SkillIcon, SkillRatings, SkillStatusBadge } from '../components/SkillParts';
import { countOf, formatDay, positivePct, skillStatus, skillTitle } from '../utils/skillDisplay';
import './Panels.css';
import './SkillsPanel.css';

type Filter = 'all' | 'needs_attention' | 'problems' | 'too_broad' | 'never_used' | 'unused' | 'used' | 'working_well';
const filters: Record<Filter, [label: string, matches: (score: SkillScore) => boolean]> = {
  all: ['All', () => true],
  needs_attention: ['Needs attention', score => score.needs_attention],
  problems: ['With problems', score => score.ai_checks.problem > 0],
  too_broad: ['Too broad', score => score.too_broad],
  never_used: ['Not used yet', score => score.never_used],
  unused: ['Unused', score => score.unused],
  used: ['Skills used', score => score.chats > 0],
  working_well: ['Working well', score => skillStatus(score) === 'Working well'],
};
const filterPills: Filter[] = ['all', 'needs_attention', 'problems', 'too_broad', 'never_used', 'unused'];

const tiles: [Filter, string, typeof Grid20Regular, string][] = [
  ['used', 'info', Grid20Regular, 'Opened in at least one chat'],
  ['working_well', 'good', CheckmarkCircle20Regular, '80% or more positive'],
  ['problems', 'problem', ErrorCircle20Regular, 'From automatic checks'],
  ['never_used', 'neutral', SubtractCircle20Regular, 'Ready for your next chat'],
];

type Compare = (first: SkillScore, second: SkillScore) => number;
const byChats: Compare = (first, second) => second.chats - first.chats
  || first.skill_name.localeCompare(second.skill_name);
const byRating: Compare = (first, second) => (positivePct(second) ?? -1) - (positivePct(first) ?? -1)
  || (second.up + second.down) - (first.up + first.down);
type Sort = 'used' | 'rated' | 'problems' | 'recent' | 'name';
const sorts: Record<Sort, [label: string, compare: Compare]> = {
  used: ['Most used', byChats],
  rated: ['Best rated', byRating],
  problems: ['Most problems', (first, second) => second.ai_checks.problem - first.ai_checks.problem],
  recent: ['Last used', (first, second) => (second.last_used ?? '').localeCompare(first.last_used ?? '')],
  name: ['Name', (first, second) => skillTitle(first.skill_name).localeCompare(skillTitle(second.skill_name))],
};

const places = ['First place', 'Second place', 'Third place'];

function pick<T extends string>(options: Record<T, unknown>, value: string | null, fallback: T): T {
  return (Object.keys(options) as T[]).find(key => key === value) ?? fallback;
}

function accessDenied(error: unknown) {
  const status = (error as AxiosError)?.response?.status;
  return status === 401 || status === 403;
}

export default function SkillsPanel() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const restoreFocus = useRestoreFocusTarget();
  const [board, setBoard] = useState<SkillScoreboard | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [status, setStatus] = useState<'loading' | 'ready' | 'error' | 'denied'>('loading');
  const [query, setQuery] = useState('');
  const [showUnused, setShowUnused] = useState(false);
  const [lastOpened, setLastOpened] = useState<string | null>(null);
  const [proposal, setProposal] = useState<SkillProposal | null>(null);
  const [reviewRequired, setReviewRequired] = useState<'unknown' | 'conflict' | null>(null);
  const [reviewed, setReviewed] = useState(false);
  const pending = useRef(false);
  const search = useRef<HTMLInputElement>(null);

  const deny = useCallback(() => {
    setBoard(null);
    setProposal(null);
    setStatus('denied');
  }, []);

  useEffect(() => {
    let current = true;
    skillEvalApi.scoreboard().then(result => {
      if (!current) return;
      setBoard({ ...result, scores: [...result.scores].sort(byChats) });
      setStatus('ready');
    }).catch(error => {
      if (!current) return;
      if (accessDenied(error)) deny();
      else setStatus('error');
    });
    return () => { current = false; };
  }, [deny, refresh]);

  const loading = status === 'loading';
  const canManage = status === 'ready' && board?.can_manage === true && board.admins_configured === true;
  const canImprove = canManage && (!reviewRequired || reviewed);
  const submitting = proposal?.state === 'submitting';
  const scores = board?.scores ?? [];

  const filter = pick<Filter>(filters, params.get('filter'), 'all');
  const sort = pick<Sort>(sorts, params.get('sort'), 'used');
  const bestRated = params.get('rank') === 'rated';
  const requested = params.get('skill');
  const selected = scores.find(score => score.skill_name === requested);
  // Keeps the last skill on screen while the panel slides out.
  if (selected && selected.skill_name !== lastOpened) setLastOpened(selected.skill_name);

  const used = scores.filter(score => score.chats > 0);
  const top = (bestRated ? used.filter(score => positivePct(score) !== null).sort(byRating) : used).slice(0, 3);
  const needle = query.trim().toLowerCase();
  const visible = scores.filter(score => filters[filter][1](score)
    && `${skillTitle(score.skill_name)} ${score.skill_name} ${score.description}`.toLowerCase().includes(needle))
    .sort(sorts[sort][1]);
  const grouped = filter === 'all' && !needle;
  const listed = grouped ? visible.filter(score => score.chats > 0) : visible;
  const idle = grouped ? visible.filter(score => !score.chats) : [];

  function setView(key: 'filter' | 'sort' | 'rank', value: string | null) {
    setParams(previous => {
      const next = new URLSearchParams(previous);
      if (value) next.set(key, value);
      else next.delete(key);
      return next;
    }, { replace: true });
  }

  function openSkill(name: string, trigger: HTMLElement | null, problems = false) {
    trigger?.focus();
    if (!pending.current) setProposal(null);
    const next = new URLSearchParams(params);
    next.set('skill', name);
    setParams(next, { state: { fromList: true, problems } });
  }

  function closeSkill() {
    if (location.state?.fromList) {
      navigate(-1);
      return;
    }
    const next = new URLSearchParams(params);
    next.delete('skill');
    setParams(next, { replace: true });
  }

  function reload() {
    setProposal(null);
    setReviewed(false);
    setStatus('loading');
    setRefresh(value => value + 1);
  }

  function clearFilters() {
    setQuery('');
    setView('filter', null);
    search.current?.focus();
  }

  async function submit(request: SkillImprovement) {
    if (!canImprove || pending.current || proposal?.skill_name !== request.skill_name) return;
    pending.current = true;
    setReviewRequired(null);
    setProposal({ ...proposal, state: 'submitting', problem: undefined });
    try {
      const result = await skillEvalApi.improve(request);
      if (typeof result?.success !== 'boolean') throw new Error('Unconfirmed improvement');
      setProposal({ ...proposal, state: result.success ? 'submitted' : 'failed' });
    } catch (error) {
      if (accessDenied(error)) {
        deny();
      } else if (skillMutationOutcomeUnknown(error) || (error as AxiosError)?.response?.status === 409) {
        setReviewRequired(skillMutationOutcomeUnknown(error) ? 'unknown' : 'conflict');
        setBoard(null);
        closeSkill();
        reload();
      } else {
        const detail = (error as AxiosError<{ detail?: unknown }>)?.response?.data?.detail;
        setProposal({ ...proposal, state: 'failed', problem: typeof detail === 'string' ? detail : undefined });
      }
    } finally {
      pending.current = false;
    }
  }

  function row(score: SkillScore) {
    const { skill_name, ai_checks: { problem }, last_used } = score;
    return (
      <tr key={skill_name}
        onClick={event => openSkill(skill_name, event.currentTarget.querySelector<HTMLElement>('.skill-open'))}>
        <th scope="row">
          <div className="skill-name">
            <SkillIcon name={skill_name} />
            <div>
              {/* The row handles the click, so the whole row opens the skill and this button serves the keyboard. */}
              <button type="button" className="skill-open" aria-haspopup="dialog" {...restoreFocus}>
                {skillTitle(skill_name)}
              </button>
              <p>{score.description}</p>
            </div>
          </div>
        </th>
        <td className="skill-cell-status">
          <SkillStatusBadge score={score} />
          {problem > 0 && (
            <button type="button" className="skill-problem-link" aria-haspopup="dialog" {...restoreFocus}
              aria-label={`${countOf(problem, 'problem')} in ${skillTitle(skill_name)}`}
              onClick={event => {
                event.stopPropagation();
                openSkill(skill_name, event.currentTarget, true);
              }}>
              {countOf(problem, 'problem')}<ChevronRight16Regular aria-hidden />
            </button>
          )}
        </td>
        <td className="skill-cell-chats">{score.chats}<span> {score.chats === 1 ? 'chat' : 'chats'}</span></td>
        <td className="skill-cell-ratings"><SkillRatings score={score} /></td>
        <td className="skill-cell-checks"><SkillCheckCounts checks={score.ai_checks} /></td>
        <td className="skill-cell-used">
          {last_used
            ? <time dateTime={last_used} title={new Date(last_used).toLocaleString()}>{formatDay(last_used)}</time>
            : 'Never'}
        </td>
        <td className="skill-cell-go"><ChevronRight16Regular aria-hidden /></td>
      </tr>
    );
  }

  return (
    <div className="panel-page skill-board">
      <div className="panel-header panel-header--inline">
        <div>
          <h1>Skill leaderboard</h1>
          <p>See which skills your team uses, whether they help, and what to fix.</p>
        </div>
        <Button className="skill-refresh" icon={<ArrowClockwise20Regular className={loading ? 'skill-spin' : undefined} />}
          disabled={loading || submitting} onClick={reload}>
          {loading ? 'Refreshing...' : 'Refresh'}
        </Button>
      </div>

      {reviewRequired && (
        <div className="skill-notice skill-tone-warning">
          <div role="alert">
            {reviewRequired === 'unknown'
              ? 'Submission outcome unknown. Your draft may already be pending.'
              : 'Draft not created. The skill or its pending proposals changed.'}{' '}
            <Link to="/proposed-skills">Review proposals</Link> before starting a new improvement.
          </div>
          {canManage && (
            <Checkbox
              label="I checked the latest proposals for duplicates."
              checked={reviewed}
              onChange={(_, data) => { setProposal(null); setReviewed(data.checked === true); }}
            />
          )}
        </div>
      )}
      {status === 'error' && board && (
        <div role="alert" className="skill-notice skill-tone-warning">
          <ErrorCircle16Regular aria-hidden />
          <span><strong>Not up to date.</strong> Refresh failed. Your previous numbers are still shown, read-only.</span>
          <Button size="small" onClick={reload}>Try again</Button>
        </div>
      )}
      {status === 'ready' && requested && !selected && (
        <div role="status" className="skill-notice">
          <Info16Regular aria-hidden />
          <span>The skill in this link is not in your team&apos;s list.</span>
          <Button size="small" onClick={closeSkill}>Dismiss</Button>
        </div>
      )}

      {status === 'denied' && (
        <div role="alert" className="skill-state">
          <LockClosed24Regular aria-hidden />
          <h2>You don&apos;t have access to skills</h2>
          <p>Ask your workspace admin for access, then refresh.</p>
        </div>
      )}
      {status === 'error' && !board && (
        <div role="alert" className="skill-state">
          <ErrorCircle20Regular aria-hidden />
          <h2>Could not load skills</h2>
          <p>We couldn&apos;t load your team&apos;s skill leaderboard.</p>
          <Button appearance="primary" onClick={reload}>Try again</Button>
        </div>
      )}
      {loading && <div role="status" className="skill-sr">{board ? 'Refreshing leaderboard' : 'Loading leaderboard'}</div>}
      {loading && !board && (
        <div className="skill-placeholder" aria-hidden>
          <div className="skill-tiles">{tiles.map(([key]) => <div key={key} />)}</div>
          <div className="skill-top">{places.map(place => <div key={place} />)}</div>
          <div />
        </div>
      )}

      {board && (
        <>
          <section className="skill-tiles" aria-label="Skill summary" aria-busy={loading}>
            {tiles.map(([key, tone, Icon, note]) => (
              <button key={key} type="button" aria-pressed={filter === key}
                onClick={() => setView('filter', filter === key ? null : key)}>
                <span>{filters[key][0]}<span className={`skill-tile-icon skill-tone-${tone}`} aria-hidden><Icon /></span></span>
                {' '}
                <strong>
                  {scores.filter(filters[key][1]).length}
                  {key === 'used' && <span> / {scores.length}</span>}
                </strong>
                {' '}
                <small>{note}</small>
              </button>
            ))}
          </section>

          {!used.length ? (
            <div role="status" className="skill-state">
              <Sparkle24Regular aria-hidden />
              <h2>Your team has not used any skills yet.</h2>
              <p>Ask Haris about your costs to get started.</p>
            </div>
          ) : (
            <section aria-labelledby="skill-top-heading">
              <div className="skill-section-heading">
                <div>
                  <h2 id="skill-top-heading"><Trophy20Regular aria-hidden />Your team&apos;s top skills</h2>
                  <p>{bestRated ? 'The skills your team rates most positively.' : 'The skills your team reaches for most.'}</p>
                </div>
                <div className="skill-switch" role="group" aria-label="Rank top skills">
                  <button type="button" aria-pressed={!bestRated} onClick={() => setView('rank', null)}>Most used</button>
                  <button type="button" aria-pressed={bestRated} onClick={() => setView('rank', 'rated')}>Best rated</button>
                </div>
              </div>
              {!top.length ? (
                <p role="status" className="skill-notice">
                  <Info16Regular aria-hidden />
                  No skill has 5 ratings yet. Rate answers in chat to fill this list.
                </p>
              ) : (
                <ol className="skill-top" aria-label="Top skills">
                  {top.map((score, index) => (
                    <li key={score.skill_name}>
                      <button type="button" aria-haspopup="dialog" {...restoreFocus}
                        onClick={event => openSkill(score.skill_name, event.currentTarget)}>
                        <span className="skill-place">
                          <b>{String(index + 1).padStart(2, '0')}</b>
                          <span>{index ? places[index] : bestRated ? 'Best rated' : 'Most used'}</span>
                          <ChevronRight16Regular aria-hidden />
                        </span>
                        <span className="skill-top-name">
                          <SkillIcon name={score.skill_name} />
                          <strong>{skillTitle(score.skill_name)}</strong>
                        </span>
                        <span className="skill-top-description">{score.description}</span>
                        <SkillStatusBadge score={score} />
                        <span className="skill-top-stats">
                          <span><b>{score.chats}</b> {score.chats === 1 ? 'chat' : 'chats'}</span>
                          <span><b>{score.up + score.down}</b> {score.up + score.down === 1 ? 'rating' : 'ratings'}</span>
                          {score.ai_checks.problem > 0 && (
                            <span className="skill-text-problem">
                              <ErrorCircle16Regular aria-hidden />{countOf(score.ai_checks.problem, 'problem')}
                            </span>
                          )}
                        </span>
                      </button>
                    </li>
                  ))}
                </ol>
              )}
            </section>
          )}

          <section aria-labelledby="skill-all-heading" aria-busy={loading}>
            <div className="skill-section-heading">
              <h2 id="skill-all-heading">All skills <span className="skill-count">{scores.length}</span></h2>
              <div className="skill-tools">
                <SearchBox ref={search} aria-label="Search skills" placeholder="Search skills" value={query}
                  onChange={(_, data) => setQuery(data.value)} />
                <Select aria-label="Sort skills" value={sort}
                  onChange={(_, data) => setView('sort', data.value === 'used' ? null : data.value)}>
                  {(Object.keys(sorts) as Sort[]).map(key => <option key={key} value={key}>{sorts[key][0]}</option>)}
                </Select>
              </div>
            </div>
            <div className="skill-filters" role="group" aria-label="Filter skills">
              {filterPills.map(key => (
                <button key={key} type="button" aria-pressed={key === filter}
                  onClick={() => setView('filter', key === 'all' ? null : key)}>
                  {filters[key][0]} <span>{scores.filter(filters[key][1]).length}</span>
                </button>
              ))}
            </div>

            <div className="skill-table">
              {!visible.length ? (
                <div role="status" className="skill-state">
                  <h3>No skills found</h3>
                  <p>Try another search or choose a different filter.</p>
                  <Button onClick={clearFilters}>Clear filters</Button>
                </div>
              ) : (
                <table aria-label="Skill leaderboard">
                  <thead>
                    <tr>
                      <th scope="col" aria-sort={sort === 'name' ? 'ascending' : undefined}>Skill</th>
                      <th scope="col">Status</th>
                      <th scope="col" aria-sort={sort === 'used' ? 'descending' : undefined}>Chats</th>
                      <th scope="col" aria-sort={sort === 'rated' ? 'descending' : undefined}>Ratings</th>
                      <th scope="col" aria-sort={sort === 'problems' ? 'descending' : undefined}>Automatic checks</th>
                      <th scope="col" aria-sort={sort === 'recent' ? 'descending' : undefined}>Last used</th>
                      <td aria-hidden />
                    </tr>
                  </thead>
                  <tbody>
                    {listed.map(row)}
                    {idle.length > 0 && (
                      <tr className="skill-idle">
                        <td colSpan={7}>
                          <button type="button" aria-expanded={showUnused} onClick={() => setShowUnused(value => !value)}>
                            <ChevronDown16Regular aria-hidden />
                            <strong>{countOf(idle.length, 'skill')} not used yet</strong>{' '}
                            <span>Explore the rest of your team&apos;s toolkit</span>
                          </button>
                        </td>
                      </tr>
                    )}
                    {showUnused && idle.map(row)}
                  </tbody>
                </table>
              )}
            </div>
            <div className="skill-table-note">
              <span role="status">
                {countOf(visible.length, 'skill')}{grouped ? ` · ${used.length} used by your team` : ' in this view'}
              </span>
              <span>Automatic checks are AI-generated &middot; Current version only</span>
            </div>
          </section>

          <aside className="skill-tip" aria-label="How ratings count">
            <span className="skill-tile-icon" aria-hidden><Chat20Regular /></span>
            <div>
              <strong>Better answers start with your feedback</strong>
              <p>
                Rate answers in chat to see which skills help. A rating only counts for the skills used in that answer.
              </p>
            </div>
            <span>5 ratings unlock a percentage</span>
          </aside>
          <div className="skill-table-note">
            <span>Team-wide, anonymous numbers</span>
            <span><ShieldCheckmark16Regular aria-hidden /> Every skill change needs approval</span>
          </div>
        </>
      )}

      <SkillDetailsDrawer open={selected !== undefined} version={refresh}
        score={selected ?? scores.find(score => score.skill_name === lastOpened)}
        focusProblems={location.state?.problems === true}
        canManage={canManage} canImprove={canImprove}
        proposal={proposal && proposal.skill_name === selected?.skill_name ? proposal : null}
        onPropose={draft => selected && setProposal({
          ...draft, id: (proposal?.id ?? 0) + 1, skill_name: selected.skill_name, state: 'editing',
        })}
        onCancel={() => setProposal(null)}
        onSubmit={submit} onDenied={deny} onClose={closeSkill} />
    </div>
  );
}
