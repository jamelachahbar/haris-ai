import { JSDOM } from 'jsdom';
import { act, createElement, forwardRef, StrictMode, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';

const api = vi.hoisted(() => ({
  scoreboard: vi.fn(),
  checks: vi.fn(),
  improve: vi.fn(),
  listProposed: vi.fn(),
  authorLatest: vi.fn(),
  rewriteUnderperforming: vi.fn(),
  share: vi.fn(),
  withdraw: vi.fn(),
  promote: vi.fn(),
  reject: vi.fn(),
  retire: vi.fn(),
}));

vi.mock('../api/harisApi', () => ({ BASE_URL: '' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('../api/platformApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/platformApi')>(),
  skillEvalApi: { scoreboard: api.scoreboard, checks: api.checks, improve: api.improve },
  skillFactoryApi: {
    listProposed: api.listProposed,
    authorLatest: api.authorLatest,
    rewriteUnderperforming: api.rewriteUnderperforming,
    share: api.share,
    withdraw: api.withdraw,
    promote: api.promote,
    reject: api.reject,
    retire: api.retire,
  },
}));

vi.mock('@fluentui/react-components', () => ({
  Button: forwardRef<HTMLButtonElement, React.ButtonHTMLAttributes<HTMLButtonElement>>(
    function Button({ children, onClick, disabled, type, 'aria-pressed': pressed, 'aria-label': label }, ref) {
      return createElement('button', { ref, onClick, disabled, type, 'aria-pressed': pressed, 'aria-label': label }, children);
    },
  ),
  SearchBox: forwardRef<HTMLInputElement, {
    value: string; onChange: (event: unknown, data: { value: string }) => void;
  }>(function SearchBox({ value, onChange }, ref) {
    return createElement('input', {
      ref, value, type: 'search',
      onChange: (event: React.ChangeEvent<HTMLInputElement>) => onChange(event, { value: event.target.value }),
    });
  }),
  Select: ({ value, children, onChange }: {
    value: string; children: ReactNode; onChange: (event: unknown, data: { value: string }) => void;
  }) => createElement('select', {
    value, onChange: (event: React.ChangeEvent<HTMLSelectElement>) => onChange(event, { value: event.target.value }),
  }, children),
  OverlayDrawer: ({ open, children }: { open: boolean; children: ReactNode }) =>
    open ? createElement('div', { role: 'dialog' }, children) : null,
  DrawerHeader: ({ children }: { children: ReactNode }) => createElement('div', null, children),
  DrawerHeaderTitle: ({ action, children }: { action: ReactNode; children: ReactNode }) =>
    createElement('div', null, createElement('h2', null, children), action),
  DrawerBody: ({ children }: { children: ReactNode }) => createElement('div', null, children),
  useRestoreFocusTarget: () => ({}),
  Checkbox: ({ label, checked, disabled, onChange }: {
    label: string; checked: boolean; disabled: boolean;
    onChange: (event: unknown, data: { checked: boolean }) => void;
  }) => createElement('label', null, createElement('input', {
    type: 'checkbox', checked, disabled,
    onChange: (event: React.ChangeEvent<HTMLInputElement>) => onChange(event, { checked: event.target.checked }),
  }), label),
  Spinner: ({ label }: { label: string }) => createElement('span', null, label),
  MessageBar: ({ children }: { children: ReactNode }) => createElement('div', null, children),
  MessageBarBody: ({ children }: { children: ReactNode }) => createElement('div', null, children),
  MessageBarTitle: ({ children }: { children: ReactNode }) => createElement('strong', null, children),
}));

import SkillsPanel from './SkillsPanel';
import ProposedSkillsPanel from './ProposedSkillsPanel';

afterEach(() => vi.resetAllMocks());

async function mount(component: ReactNode) {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
  for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
    Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
  }
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(component));
  return {
    host,
    async cleanup() {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    },
  };
}

describe('SkillsPanel', () => {
  const title = 'Cost analysis';
  const score = {
    skill_name: 'cost-analysis', description: 'Explain costs by service.', chats: 3, last_used: '2026-01-02T03:04:05Z',
    up: 1, down: 0, positive_pct: null, approved_updates: 2, builtin: false, created_at: null, age_days: 200,
    ai_checks: { followed: 2, problem: 0, not_needed: 3 },
    needs_attention: false, too_broad: true, unused: false, never_used: false,
  };
  const board = { count: 1, scores: [score], can_manage: true, admins_configured: true };

  beforeEach(() => { api.checks.mockResolvedValue({ checks: [] }); });

  const names = (host: HTMLElement) => [...host.querySelectorAll('.skill-open')].map(item => item.textContent);
  const topNames = (host: HTMLElement) => [...host.querySelectorAll('.skill-top strong')].map(item => item.textContent);

  async function showBoard(path = '/skills') {
    const { host, cleanup } = await mount(
      createElement(MemoryRouter, { initialEntries: [path] }, createElement(SkillsPanel)));
    onTestFinished(cleanup);
    window.HTMLElement.prototype.scrollIntoView = () => {};
    // Filter buttons end in a count, which is not part of their label here.
    const button = (label: string) => [...host.querySelectorAll('button')].find(item =>
      item.getAttribute('aria-label') === label || item.textContent!.replace(/ \d+$/, '') === label)!;
    const fill = (change: string, reason: string) => act(async () => {
      host.querySelectorAll('textarea').forEach((input, index) => {
        input.value = index === 0 ? change : reason;
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });
    return { host, button, fill, click: (label: string) => act(async () => button(label).click()) };
  }

  it.each([
    [1, 0, null, '1 of 5 ratings', 'Not enough data'],
    [4, 0, 100, '4 of 5 ratings', 'Not enough data'],
    [3, 2, 60, '60% positive', 'Mixed'],
    [4, 1, 80, '80% positive', 'Working well'],
    [4, 2, 66.7, '66.7% positive', 'Mixed'],
  ] as const)('shows %i up and %i down separately from current checks', async (up, down, positive_pct, ratings, status) => {
    api.scoreboard.mockResolvedValue({ ...board, scores: [
      { ...score, up, down, positive_pct, too_broad: false, ai_checks: { ...score.ai_checks, unclear: 999 } },
    ] });
    const { host } = await showBoard();
    expect(api.scoreboard).toHaveBeenCalledWith();
    expect([...host.querySelectorAll('thead th')].map(item => item.textContent))
      .toEqual(['Skill', 'Status', 'Chats', 'Ratings', 'Automatic checks', 'Last used']);
    const cells = host.querySelectorAll('tbody td');
    expect(cells[0].textContent).toBe(status);
    expect(cells[1].textContent).toBe('3 chats');
    expect(cells[2].textContent).toBe(`Thumbs up: ${up} Thumbs down: ${down}${ratings}`);
    expect(cells[3].textContent).toBe('Followed: 2 Problem: 0 Not needed: 3 ');
    expect(cells[4].querySelector('time')?.dateTime).toBe(score.last_used);
    expect(host.textContent).not.toMatch(/unclear|999|helpful|grade|underperforming/i);
  });

  it('filters the full snapshot by server flags, keeping the top three stable', async () => {
    const scores = [
      { ...score, skill_name: 'new', chats: 0, last_used: null, age_days: 1, too_broad: false, never_used: true },
      { ...score, skill_name: 'old', chats: 1, unused: true, too_broad: false },
      score,
      { ...score, skill_name: 'review', chats: 7, builtin: true, needs_attention: true, too_broad: false,
        ai_checks: { followed: 0, problem: 3, not_needed: 0 } },
    ];
    api.scoreboard.mockResolvedValue({ ...board, count: scores.length, scores });
    const { host, click, button } = await showBoard();
    const used = ['Review', title, 'Old'];
    const cases = {
      'Needs attention': ['Review'], 'With problems': ['Review'], 'Too broad': [title], 'Not used yet': ['New'],
      Unused: ['Old'], All: used,
    };
    expect([...host.querySelectorAll('.skill-filters button')].map(item => item.textContent))
      .toEqual(['All 4', 'Needs attention 1', 'With problems 1', 'Too broad 1', 'Not used yet 1', 'Unused 1']);
    for (const [label, expected] of Object.entries(cases)) {
      await click(label);
      expect(button(label).getAttribute('aria-pressed')).toBe('true');
      expect(names(host)).toEqual(expected);
      expect(topNames(host)).toEqual(used);
    }
    const group = [...host.querySelectorAll('button')].find(item => item.textContent!.startsWith('1 skill not used yet'))!;
    expect(group.getAttribute('aria-expanded')).toBe('false');
    await act(async () => group.click());
    expect(names(host)).toEqual([...used, 'New']);
    expect(host.querySelector('tbody tr:last-child')?.textContent).toContain('Never');
    expect(api.scoreboard).toHaveBeenCalledTimes(1);
  });

  it('ranks the best rated by percentage and leaves out skills with too few ratings', async () => {
    api.scoreboard.mockResolvedValue({ ...board, scores: [
      { ...score, skill_name: 'popular', chats: 9, up: 4, down: 0 },
      { ...score, skill_name: 'mixed', chats: 5, up: 3, down: 2, positive_pct: 60 },
      { ...score, skill_name: 'loved', chats: 2, up: 9, down: 1, positive_pct: 90 },
    ] });
    const { host, click } = await showBoard();
    expect(topNames(host)).toEqual(['Popular', 'Mixed', 'Loved']);
    await click('Best rated');
    expect(topNames(host)).toEqual(['Loved', 'Mixed']);
    expect(names(host)).toEqual(['Popular', 'Mixed', 'Loved']);
  });

  it('distinguishes initial errors, empty snapshots and empty subsets', async () => {
    api.scoreboard.mockRejectedValueOnce(new Error()).mockResolvedValueOnce({ ...board, count: 0, scores: [] })
      .mockResolvedValueOnce(board);
    const { host, click } = await showBoard();
    expect(host.querySelector('[role=alert]')?.textContent).toMatch(/could not load/i);
    expect(host.textContent).not.toContain('not used any skills');
    await click('Refresh');
    expect(host.textContent).toContain('not used any skills');
    await click('Refresh');
    await click('Unused');
    expect(host.textContent).toContain('No skills found');
    expect(topNames(host)).toEqual([title]);
    await click('Clear filters');
    expect(names(host)).toEqual([title]);
    expect(document.activeElement).toBe(host.querySelector('input[type=search]'));
  });

  it('uses the server classifications at the rating, current-check and inactivity boundaries', async () => {
    const base = { ...score, too_broad: false, ai_checks: { followed: 1, problem: 0, not_needed: 3 } };
    const unused = { ...base, chats: 0, last_used: null, never_used: true, age_days: 180, unused: true };
    const scores = [
      { ...base, skill_name: 'four-ratings', up: 1, down: 3 },
      { ...base, skill_name: 'five-ratings', up: 2, down: 3, positive_pct: 40, needs_attention: true },
      { ...base, skill_name: 'half-positive', up: 3, down: 3, positive_pct: 50 },
      { ...base, skill_name: 'four-checks' },
      { ...score, skill_name: 'five-checks' },
      { ...base, skill_name: 'half-not-needed', ai_checks: { followed: 1, problem: 2, not_needed: 3 } },
      { ...unused, skill_name: 'day-179', age_days: 179, unused: false },
      { ...unused, skill_name: 'day-180' },
      { ...unused, skill_name: 'built-in', builtin: true, unused: false },
    ];
    api.scoreboard.mockResolvedValue({ ...board, count: scores.length, scores });
    const { host, click } = await showBoard();
    await click('Needs attention');
    expect(names(host)).toEqual(['Five ratings']);
    await click('Too broad');
    expect(names(host)).toEqual(['Five checks']);
    await click('Unused');
    expect(names(host)).toEqual(['Day 180']);
    await click('Not used yet');
    expect(names(host)).toEqual(['Built in', 'Day 179', 'Day 180']);
  });

  it('ignores a late administrator response from a superseded load', async () => {
    let resolveOld!: (result: typeof board) => void;
    let resolveCurrent!: (result: typeof board) => void;
    api.scoreboard.mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve; }))
      .mockReturnValueOnce(new Promise(resolve => { resolveCurrent = resolve; }));
    const { host, cleanup } = await mount(createElement(StrictMode, null,
      createElement(MemoryRouter, { initialEntries: ['/skills?skill=cost-analysis'] }, createElement(SkillsPanel))));
    onTestFinished(cleanup);
    expect(host.textContent).toContain('Loading leaderboard');
    expect(host.querySelector('table')).toBeNull();
    await act(async () => resolveCurrent({ ...board, can_manage: false }));
    await act(async () => resolveOld({ ...board, scores: [{ ...score, skill_name: 'outdated' }] }));
    expect(names(host)).toEqual([title]);
    expect(host.querySelector('[role=dialog] h2')?.textContent).toBe(title);
    expect(host.textContent).not.toContain('Propose improvement');
  });

  it.each([
    { can_manage: false }, { admins_configured: false }, { can_manage: undefined },
    { admins_configured: undefined }, { can_manage: 'true' },
  ])('does not expose an improvement action with %o', async permissions => {
    api.scoreboard.mockResolvedValue({ ...board, ...permissions });
    const { host, button, click } = await showBoard();
    await click(title);
    expect(host.querySelector('[role=dialog] h2')?.textContent).toBe(title);
    expect(button('Propose improvement')).toBeUndefined();
    expect(host.querySelector('form')).toBeNull();
    expect(api.improve).not.toHaveBeenCalled();
  });

  it('withdraws permissions during refresh and on stale data, then clears results on denial', async () => {
    let rejectRefresh!: (error: Error) => void;
    api.scoreboard.mockResolvedValueOnce(board)
      .mockReturnValueOnce(new Promise((_, reject) => { rejectRefresh = reject; }))
      .mockResolvedValueOnce({ ...board, can_manage: false })
      .mockRejectedValueOnce({ response: { status: 403 } });
    const { host, button, click } = await showBoard();
    await click(title);
    await click('Propose improvement');
    await click('Refresh');
    expect(button('Refreshing...').disabled).toBe(true);
    expect(host.querySelector('form')).toBeNull();
    expect(button('Propose improvement')).toBeUndefined();
    await act(async () => rejectRefresh(new Error()));
    expect(host.querySelector('[role=alert]')?.textContent).toMatch(/not up to date.*read-only/i);
    expect(names(host)).toEqual([title]);
    expect(button('Propose improvement')).toBeUndefined();
    await click('Refresh');
    expect(host.querySelector('[role=alert]')).toBeNull();
    expect(button('Propose improvement')).toBeUndefined();
    await click('Refresh');
    expect(host.querySelector('[role=alert]')?.textContent).toMatch(/don't have access/i);
    expect(host.textContent).not.toContain(title);
    expect(api.improve).not.toHaveBeenCalled();
  });

  it('requires both fields, submits once, and links to review without changing the skill', async () => {
    api.scoreboard.mockResolvedValue(board);
    let finish!: () => void;
    api.improve.mockReturnValue(new Promise(resolve => { finish = () => resolve({ success: true, status: 'proposed' }); }));
    const { host, click, button, fill } = await showBoard();
    await click(title);
    await click('Propose improvement');
    expect(host.textContent).toMatch(/private until you share it.*leave out names, IDs.*secrets/i);
    const inputs = host.querySelectorAll('textarea');
    expect([...inputs].map(input => [input.labels[0].textContent, input.maxLength, input.required]))
      .toEqual([['What should change?', 4000, true], ['Why?', 1000, true]]);
    expect(button('Create draft').disabled).toBe(true);
    await fill('Group totals', '  ');
    expect(button('Create draft').disabled).toBe(true);
    await click('Cancel');
    expect(document.activeElement).toBe(button('Propose improvement'));
    await click('Propose improvement');
    await fill(' Group totals ', ' Compare costs ');
    await act(async () => {
      button('Create draft').click();
      button('Create draft').click();
    });
    expect(api.improve.mock.calls).toEqual([[{ skill_name: score.skill_name, change: 'Group totals', reason: 'Compare costs' }]]);
    for (const label of ['Creating draft...', 'Cancel', 'Refresh', 'Close skill details', 'Propose improvement']) {
      expect(button(label).disabled).toBe(true);
    }
    await act(async () => finish());
    expect(host.querySelector('form')).toBeNull();
    expect(host.querySelector('[role=dialog] [role=status]')?.textContent).toContain('The skill has not changed');
    expect(document.activeElement?.getAttribute('href')).toBe('/proposed-skills');
    expect(host.querySelector('.skill-history dd')?.textContent).toBe('2');
    expect(api.promote).not.toHaveBeenCalled();
    expect(api.retire).not.toHaveBeenCalled();
  });

  it.each([
    [{ response: { status: 400, data: { detail: "The model's reply was cut off. No draft was saved." } } }, /cut off\. No draft was saved/],
    [{ response: { status: 422, data: { detail: [{ msg: 'too long' }] } } }, /Check both fields/],
  ] as const)('keeps the improvement and says why it failed: %o', async (error, message) => {
    api.scoreboard.mockResolvedValue(board);
    api.improve.mockRejectedValueOnce(error);
    const { host, click, fill } = await showBoard();
    await click(title);
    await click('Propose improvement');
    await fill('Group totals', 'Compare costs');
    await click('Create draft');
    expect(host.querySelector('form [role=alert]')?.textContent).toMatch(message);
    expect(host.querySelector('textarea')?.value).toBe('Group totals');
  });

  it.each([401, 403])('clears the leaderboard and never retries after %i', async status => {
    api.scoreboard.mockResolvedValue(board);
    api.improve.mockRejectedValue({ response: { status } });
    const { host, click, button, fill } = await showBoard();
    await click(title);
    await click('Propose improvement');
    await fill('Group totals', 'Compare costs');
    await click('Create draft');
    expect(api.improve).toHaveBeenCalledTimes(1);
    expect(api.scoreboard).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[role=alert]')?.textContent).toMatch(/don't have access/i);
    expect(button('Propose improvement')).toBeUndefined();
    expect(host.querySelector('form, table, [role=dialog]')).toBeNull();
    expect(host.textContent).not.toContain(title);
  });

  it.each([
    [{ response: { status: 409 } }, /not created.*changed/i],
    [{ response: { status: 503, data: { detail: { code: 'outcome_unknown' } } } }, /outcome unknown.*pending/i],
    [{ response: { status: 500 } }, /outcome unknown.*pending/i],
    [new Error('offline'), /outcome unknown.*pending/i],
  ] as const)('requires a fresh review and a blank improvement after %o', async (error, message) => {
    let finish!: (result: typeof board) => void;
    api.scoreboard.mockResolvedValueOnce(board).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
      .mockResolvedValue(board);
    api.improve.mockRejectedValueOnce(error);
    const { host, click, button, fill } = await showBoard();
    const confirm = () => act(async () => host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
    await click(title);
    await click('Propose improvement');
    await fill('Group totals', 'Compare costs');
    await click('Create draft');
    expect(host.querySelector('[role=alert]')?.textContent).toMatch(message);
    expect(host.textContent).not.toMatch(/failed/i);
    expect(host.querySelector('a')?.getAttribute('href')).toBe('/proposed-skills');
    expect(host.querySelector('form, table, input')).toBeNull();
    expect(api.scoreboard).toHaveBeenCalledTimes(2);
    await act(async () => finish(board));
    expect(host.querySelector('[role=dialog]')).toBeNull();
    await click(title);
    expect(button('Propose improvement').disabled).toBe(true);
    await confirm();
    await click('Refresh');
    expect(button('Propose improvement').disabled).toBe(true);
    await confirm();
    await click('Propose improvement');
    expect([...host.querySelectorAll('textarea')].map(input => input.value)).toEqual(['', '']);
    expect(button('Create draft').disabled).toBe(true);
    expect(api.improve).toHaveBeenCalledTimes(1);
  });

  it('keeps uncertainty visible without recovering stale permissions if the new read fails or access changes', async () => {
    api.scoreboard.mockResolvedValueOnce(board).mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ ...board, can_manage: false });
    api.improve.mockRejectedValueOnce(new Error('offline'));
    const { host, click, fill, button } = await showBoard();
    await click(title);
    await click('Propose improvement');
    await fill('Group totals', 'Compare costs');
    await click('Create draft');
    expect(host.textContent).toMatch(/outcome unknown/i);
    expect(host.querySelector('table, form, input')).toBeNull();
    await click('Refresh');
    await click(title);
    expect(host.textContent).toMatch(/outcome unknown/i);
    expect(host.querySelector('form, input[type=checkbox]')).toBeNull();
    expect(button('Propose improvement')).toBeUndefined();
    expect(api.improve).toHaveBeenCalledTimes(1);
  });

  const failing = { ...score, too_broad: false, ai_checks: { followed: 1, problem: 2, not_needed: 1 } };
  const checks = [
    { result: 'problem', kind: 'missing_step', step: 'query_costs', step_available: true, checked_on: '2026-01-02' },
    { result: 'followed', kind: null, step: 'query_adx_database', step_available: false, checked_on: '2026-01-01' },
  ];

  it('explains problems in plain words and fills in the proposal from the one chosen', async () => {
    api.scoreboard.mockResolvedValue({ ...board, scores: [failing] });
    api.checks.mockResolvedValue({ checks });
    const { host, click } = await showBoard();
    await click(`2 problems in ${title}`);
    expect(api.checks.mock.calls).toEqual([[score.skill_name]]);
    const panel = host.querySelector('[role=dialog]')!;
    expect(panel.querySelector('.skill-why p')?.textContent).toBe(
      'Used in 3 chats. Automatic checks found 2 problems. There are not enough ratings to know how well it helps.');
    expect([...panel.querySelectorAll('.skill-problems li')].map(item => item.querySelector('strong')?.textContent))
      .toEqual(['Haris skipped a step this skill asks for.']);
    expect(panel.querySelector('.skill-problems time')?.getAttribute('datetime')).toBe('2026-01-02');
    expect(panel.textContent).toContain('Only the 2 latest checks');
    expect(panel.querySelector('.skill-recent-checks')?.textContent).toContain('query_adx_database is not connected here');
    await click('Propose improvement for query_costs');
    expect([...panel.querySelectorAll('textarea')].map(input => input.value))
      .toEqual(['Review and update the query_costs step in this skill.', 'Haris skipped a step this skill asks for.']);
  });

  it('shows only the check results of the open skill and can retry them', async () => {
    let resolveFirst!: (result: { checks: typeof checks }) => void;
    api.scoreboard.mockResolvedValue({ ...board, scores: [failing, { ...failing, skill_name: 'other', chats: 1 }] });
    api.checks.mockReturnValueOnce(new Promise(resolve => { resolveFirst = resolve; }))
      .mockRejectedValueOnce({ response: { status: 503 } }).mockResolvedValueOnce({ checks: [checks[1]] });
    const { host, click } = await showBoard();
    await click(title);
    await click('Close skill details');
    await click('Other');
    await act(async () => resolveFirst({ checks }));
    expect(host.textContent).toContain('Could not load the check results');
    expect(host.textContent).not.toContain('query_costs');
    await click('Try again');
    expect(host.textContent).not.toContain('Could not load');
    expect(host.textContent).toContain('query_adx_database');
  });

  it('clears everything when access to the check results is refused', async () => {
    api.scoreboard.mockResolvedValue({ ...board, scores: [failing] });
    api.checks.mockRejectedValue({ response: { status: 403 } });
    const { host, click } = await showBoard();
    await click(title);
    expect(host.querySelector('[role=alert]')?.textContent).toMatch(/don't have access/i);
    expect(host.querySelector('table, [role=dialog]')).toBeNull();
  });

  it('opens a shared link, skips empty check requests and reports a link to a missing skill', async () => {
    api.scoreboard.mockResolvedValue({ ...board, scores: [
      { ...score, too_broad: false, ai_checks: { followed: 0, problem: 0, not_needed: 0 } },
    ] });
    const { host, click } = await showBoard('/skills?skill=cost-analysis');
    expect(host.querySelector('[role=dialog]')?.textContent).toContain('No results yet');
    expect(api.checks).not.toHaveBeenCalled();
    await click('Close skill details');
    expect(host.querySelector('[role=dialog]')).toBeNull();

    const missing = await showBoard('/skills?skill=retired&filter=toString');
    expect(missing.host.querySelector('[role=dialog]')).toBeNull();
    expect(missing.host.textContent).toContain('not in your team');
    expect(names(missing.host)).toEqual([title]);
    await missing.click('Dismiss');
    expect(missing.host.textContent).not.toContain('not in your team');
  });

  it.skipIf(!process.env.HARIS_TEST_UI_URL || !process.env.HARIS_TEST_BROWSER_MODULE)(
    'checks skill mutations on mobile dark and desktop light in Edge', async () => {
      const { origin, hostname } = new URL(process.env.HARIS_TEST_UI_URL!);
      expect(['127.0.0.1', 'localhost']).toContain(hostname);
      const { chromium } = await import(process.env.HARIS_TEST_BROWSER_MODULE!);
      const browser = await chromium.launch({ channel: 'msedge', headless: true });
      const scores = [
        score,
        { ...score, skill_name: 'reservations', chats: 12, up: 4, down: 1, positive_pct: 80, too_broad: false,
          ai_checks: { followed: 1, problem: 1, not_needed: 0 } },
        { ...score, skill_name: 'a'.repeat(64), chats: 8, too_broad: false },
        { ...score, skill_name: 'new', chats: 0, never_used: true, last_used: null, too_broad: false },
      ];
      try {
        for (const [width, theme] of [[390, 'dark'], [1440, 'light']] as const) {
          const page = await browser.newPage({ viewport: { width, height: 844 }, serviceWorkers: 'block' });
          const posts: unknown[] = [];
          const revision = { skill_name: 'cost-analysis', category: 'finops', proposal_id: 'private-rewrite', etag: 'a'.repeat(96) };
          const unknown = { status: 503, json: { detail: { code: 'outcome_unknown' } } };
          let improvements = 0;
          let withdrawals = 0;
          await page.addInitScript((mode: string) => {
            localStorage.setItem('haris_tour_seen', 'true');
            localStorage.setItem('finelle-theme-mode', mode);
          }, theme);
          await page.route('**/*', async (route: {
            request: () => { url: () => string; method: () => string; postDataJSON: () => unknown; headers: () => Record<string, string> };
            continue: () => Promise<void>; abort: () => Promise<void>; fulfill: (options: object) => Promise<void>;
          }) => {
            const request = route.request();
            const url = new URL(request.url());
            if (url.origin !== origin) return route.abort();
            const path = url.pathname;
            if (path === '/env-config.js') return route.fulfill({ contentType: 'application/javascript', body: 'window._env_ = {};' });
            if (path === '/health') return route.fulfill({ json: { demo_mode: false } });
            if (!path.startsWith('/api/')) return route.continue();
            if (request.method() === 'POST') posts.push([path, request.postDataJSON(), request.headers()['x-requested-with']]);
            if (path === '/api/auth/check') return route.fulfill({ json: { authenticated: true, user: { username: 'test' } } });
            if (path === '/api/skill-eval/scoreboard') return route.fulfill({ json: { ...board, count: scores.length, scores } });
            if (path.endsWith('/checks')) return route.fulfill({ json: { checks } });
            if (path === '/api/skill-eval/improve') {
              return route.fulfill(++improvements === 1 ? unknown : { json: { success: true, status: 'proposed' } });
            }
            if (path === '/api/skill-factory/proposed') {
              const proposed = withdrawals === 2 ? [] : [{
                ...revision, etag: withdrawals ? 'v2' : revision.etag, private_draft: true, can_withdraw: true, can_share: false,
                content: withdrawals ? 'Updated draft' : 'Original draft', action: 'update', reason: 'Review',
              }];
              return route.fulfill({ json: { proposed, count: proposed.length, active: [], can_manage: false, admins_configured: true } });
            }
            if (path === '/api/skill-factory/withdraw') {
              return route.fulfill(++withdrawals === 1 ? unknown : { json: { success: true, status: 'withdrawn' } });
            }
            return route.fulfill({ json: {} });
          });
          await page.goto(`${origin}/skills`, { waitUntil: 'domcontentloaded' });
          const table = page.getByRole('table', { name: 'Skill leaderboard' });
          await table.getByText('80% positive').waitFor();
          expect(await page.locator('html').getAttribute('data-theme')).toBe(theme);
          expect(await table.getByRole('rowheader').count()).toBe(3);
          const fits = (selector: string) => page.locator(selector).evaluate((panel: HTMLElement) =>
            panel.scrollWidth <= panel.clientWidth && panel.getBoundingClientRect().right <= window.innerWidth);
          expect(await fits('.skill-board')).toBe(true);
          expect(await table.getByRole('row').nth(1).evaluate((row: HTMLElement) => getComputedStyle(row).display))
            .toBe(width === 390 ? 'grid' : 'table-row');

          const drawer = page.getByRole('dialog');
          const focused = (name: string) => page.waitForFunction(
            (label: string) => document.activeElement?.textContent?.startsWith(label), name);
          const problem = table.getByRole('button', { name: '1 problem in Reservations' });
          await problem.press('Enter');
          await drawer.getByText('Haris skipped a step this skill asks for.').waitFor();
          expect(new URL(page.url()).search).toBe('?skill=reservations');
          await expect.poll(() => fits('.skill-drawer')).toBe(true);
          await page.keyboard.press('Escape');
          await drawer.waitFor({ state: 'detached' });
          await focused('1 problem');
          await table.getByText('Explain costs by service.').first().click();
          await drawer.waitFor();
          await page.goBack();
          await drawer.waitFor({ state: 'detached' });
          expect(new URL(page.url()).search).toBe('');
          await page.goForward();
          await drawer.waitFor();
          await drawer.getByRole('button', { name: 'Close skill details' }).click();
          await drawer.waitFor({ state: 'detached' });

          await page.getByRole('button', { name: 'Too broad 1' }).click();
          await page.getByText('1 skill in this view').waitFor();
          expect(await table.locator('.skill-open').allTextContents()).toEqual([title]);
          expect(await page.locator('.skill-top li').count()).toBe(3);
          const openSkill = table.getByRole('button', { name: title });
          const improve = drawer.getByRole('button', { name: 'Propose improvement', exact: true });
          await openSkill.press('Enter');
          await improve.press('Enter');
          await drawer.getByLabel('What should change?').fill('Group totals');
          await drawer.getByLabel('Why?').fill('Compare costs');
          await expect.poll(() => fits('.skill-drawer')).toBe(true);
          await drawer.getByRole('button', { name: 'Create draft' }).click();
          await page.getByRole('alert').filter({ hasText: /outcome unknown/i }).waitFor();
          await drawer.waitFor({ state: 'detached' });
          await openSkill.press('Enter');
          expect(await improve.isDisabled()).toBe(true);
          expect(await drawer.getByRole('textbox').count()).toBe(0);
          expect(improvements).toBe(1);
          await page.keyboard.press('Escape');
          await drawer.waitFor({ state: 'detached' });
          await page.getByRole('checkbox', { name: /checked the latest proposals/ }).press('Space');
          await openSkill.press('Enter');
          await improve.press('Enter');
          expect(await drawer.getByLabel('What should change?').inputValue()).toBe('');
          await drawer.getByLabel('What should change?').fill('Revised totals');
          await drawer.getByLabel('Why?').fill('Compare costs');
          await drawer.getByRole('button', { name: 'Create draft' }).click();
          await drawer.getByText('Draft created. The skill has not changed.').waitFor();
          await drawer.getByRole('link', { name: 'Review it in Proposed skills' }).click();
          const panel = page.locator('.skill-review');
          const withdraw = panel.getByRole('button', { name: 'Withdraw draft' });
          const confirm = panel.getByRole('button', { name: 'Confirm withdrawal' });
          await withdraw.press('Enter');
          expect(await panel.getByRole('button', { name: /reject|promote|share/i }).count()).toBe(0);
          expect(await confirm.getAttribute('aria-describedby')).toBe(await panel.getByText(/Permanently delete/).getAttribute('id'));
          expect(await panel.evaluate((element: HTMLElement) => element.scrollWidth <= element.clientWidth
            && element.getBoundingClientRect().right <= window.innerWidth)).toBe(true);
          await confirm.press('Escape');
          expect(await withdraw.evaluate((element: HTMLElement) => element === document.activeElement)).toBe(true);
          expect(withdrawals).toBe(0);
          await withdraw.press('Enter');
          await confirm.press('Enter');
          await panel.getByRole('alert').filter({ hasText: /outcome unknown/i }).waitFor();
          await panel.getByText('Updated draft').waitFor();
          expect(await confirm.count()).toBe(0);
          expect(withdrawals).toBe(1);
          await withdraw.click();
          await confirm.click();
          await panel.getByText('Withdrew cost-analysis.').waitFor();
          expect(posts).toEqual([
            ...['Group totals', 'Revised totals'].map(change => ['/api/skill-eval/improve', {
              skill_name: score.skill_name, change, reason: 'Compare costs',
            }, 'XMLHttpRequest']),
            ...[revision.etag, 'v2'].map(etag => ['/api/skill-factory/withdraw', {
              ...revision, etag, confirm_withdraw: true,
            }, 'XMLHttpRequest']),
          ]);
          await page.close();
        }
      } finally {
        await browser.close();
      }
    }, 90000,
  );
});

describe('ProposedSkillsPanel', () => {
  const revision = { skill_name: 'cost-analysis', category: 'finops', proposal_id: 'draft-1', etag: '"v1"' };
  const entry = {
    ...revision, private_draft: false, action: 'create', created_at: '2026-01-02T03:04:05Z', base_hash: null,
    size_bytes: 64, reason: 'Reuse the cost review',
    content: '\n  # Draft\n<img src="ignored"> [link](https://example.test)\n\tend  \n',
  };
  const list = { count: 1, proposed: [entry], active: [], can_manage: true, admins_configured: true };
  const privateDraft = { ...entry, private_draft: true, can_share: true, can_withdraw: true };
  const empty = { ...list, count: 0, proposed: [] };
  const live = { skill_name: revision.skill_name, category: revision.category, etag: '"active-v1"' };
  const active = { ...live, approved_updates: 2, builtin_override: true };
  const update = {
    ...entry, action: 'update', base_hash: 'a'.repeat(64), base_content: 'Old text',
    content: '<img src="ignored">\n[link](https://example.test)\n',
    diff: '--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1,2 @@\n-Old text\n\\ No newline at end of file\n+<img src="ignored">\n+[link](https://example.test)\n',
  };

  function button(host: HTMLElement, label: string) {
    return [...host.querySelectorAll('button')].find(item => item.textContent === label)!;
  }

  async function showProposals() {
    const { host, cleanup } = await mount(createElement(ProposedSkillsPanel));
    onTestFinished(cleanup);
    return {
      host,
      review: () => act(async () => host.querySelector('input')!.click()),
      click: (label: string) => act(async () => button(host, label).click()),
    };
  }

  it.each([
    { admins_configured: false, can_manage: true },
    { admins_configured: true, can_manage: false },
    { admins_configured: undefined, can_manage: undefined },
  ])('lets the author share only after reviewing the private preview with %o', async permissions => {
    api.listProposed.mockResolvedValueOnce({ ...list, ...permissions, proposed: [privateDraft], active: [active] })
      .mockResolvedValueOnce({ ...list, ...permissions, proposed: [{ ...entry, etag: '"shared"' }] });
    api.share.mockResolvedValue({ success: true, proposal_id: 'new', etag: '"shared"' });
    const { host, review, click } = await showProposals();
    expect(host.textContent).toMatch(/private draft.*only you/i);
    expect(host.textContent).toMatch(/everyone in your tenant/i);
    expect(host.textContent).toMatch(/private details/i);
    expect(host.textContent).toContain(entry.reason);
    expect(host.querySelector('pre')!.textContent).toBe(entry.content);
    expect(host.querySelector('img, a')).toBeNull();
    expect([...host.querySelectorAll('button')].map(item => item.textContent)).toEqual([
      'Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh', 'Withdraw draft', 'Share with tenant',
    ]);
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    await click('Share with tenant');
    await review();
    expect(api.share).not.toHaveBeenCalled();
    await click('Share with tenant');
    expect(api.share.mock.calls).toEqual([[{ ...revision, confirm_share: true }]]);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(button(host, 'Share with tenant')).toBeUndefined();
    expect(host.querySelector('input')).toBeNull();
  });

  it.each([false, true])('allows only confirmed withdrawal of an unshareable private rewrite (admin: %s)', async can_manage => {
    const rewrite = { ...privateDraft, action: 'update', base_hash: 'old', can_share: false };
    api.listProposed.mockResolvedValueOnce({ ...list, can_manage, proposed: [rewrite] }).mockResolvedValueOnce(empty);
    api.withdraw.mockResolvedValue({ success: true, status: 'withdrawn' });
    const { host, click } = await showProposals();
    expect([...host.querySelectorAll('button')].map(item => item.textContent)).toEqual([
      'Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh', 'Withdraw draft',
    ]);
    await click('Withdraw draft');
    expect(host.textContent).toMatch(/permanently delete.*finops.*cost-analysis/i);
    expect(host.textContent).toContain(revision.etag);
    await click('Cancel');
    expect(button(host, 'Confirm withdrawal')).toBeUndefined();
    expect(api.withdraw).not.toHaveBeenCalled();
    await click('Withdraw draft');
    await act(async () => {
      button(host, 'Confirm withdrawal').click();
      button(host, 'Confirm withdrawal').click();
    });
    expect(api.withdraw.mock.calls).toEqual([[{ ...revision, confirm_withdraw: true }]]);
    expect(api.reject).not.toHaveBeenCalled();
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('Withdrew cost-analysis.');
    expect(host.querySelector('pre')).toBeNull();
  });

  it.each([undefined, false, 'true'])('requires strict private capabilities even for an admin: %s', async flag => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [{ ...privateDraft, can_share: flag, can_withdraw: flag }] });
    const { host } = await showProposals();
    expect([...host.querySelectorAll('button')].map(item => item.textContent)).toEqual([
      'Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh',
    ]);
  });

  it.each([true, false])('never applies owner flags to shared rows (admin: %s)', async can_manage => {
    api.listProposed.mockResolvedValue({ ...list, can_manage, proposed: [{ ...entry, can_share: true, can_withdraw: true }] });
    const { host } = await showProposals();
    expect([...host.querySelectorAll('button')].map(item => item.textContent))
      .toEqual(can_manage
        ? ['Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh', 'Promote', 'Reject']
        : ['Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh']);
  });

  it('separates sharing consent from withdrawal, cancels on Escape and clears confirmation on refresh', async () => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [privateDraft] });
    const { host, click, review } = await showProposals();
    await review();
    await click('Withdraw draft');
    expect(button(host, 'Share with tenant')).toBeUndefined();
    await act(async () => {
      const confirm = button(host, 'Confirm withdrawal');
      confirm.focus();
      confirm.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    });
    expect(document.activeElement).toBe(button(host, 'Withdraw draft'));
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    await click('Withdraw draft');
    await click('Refresh');
    expect(button(host, 'Confirm withdrawal')).toBeUndefined();
    expect(api.withdraw).not.toHaveBeenCalled();
    expect(api.share).not.toHaveBeenCalled();
  });

  it.each([403, 409])('clears withdrawal confirmation and respects %i', async status => {
    api.listProposed.mockResolvedValueOnce({ ...list, proposed: [privateDraft] })
      .mockResolvedValueOnce({ ...list, proposed: [{ ...privateDraft, etag: 'v2' }] });
    api.withdraw.mockRejectedValue({ response: { status } });
    const { host, click } = await showProposals();
    await click('Withdraw draft');
    await click('Confirm withdrawal');
    expect(api.withdraw).toHaveBeenCalledTimes(1);
    expect(button(host, 'Confirm withdrawal')).toBeUndefined();
    expect(host.textContent).toMatch(status === 403 ? /access denied/i : /revision changed/i);
    expect(api.listProposed).toHaveBeenCalledTimes(status === 403 ? 1 : 2);
    expect(!!host.querySelector('pre')).toBe(status === 409);
  });

  it('never promotes a private draft and requires fresh consent after a share conflict', async () => {
    const replacement = { ...revision, etag: '"v2"', proposal_id: 'draft-2' };
    api.listProposed.mockResolvedValueOnce({ ...list, proposed: [privateDraft] })
      .mockResolvedValueOnce({ ...list, proposed: [{ ...privateDraft, ...replacement, content: 'Revised' }] })
      .mockResolvedValueOnce(empty);
    api.share.mockRejectedValueOnce({ response: { status: 409 } }).mockResolvedValueOnce({ success: true });
    const { host, review, click } = await showProposals();
    expect(button(host, 'Promote')).toBeUndefined();
    await review();
    await act(async () => {
      button(host, 'Share with tenant').click();
      button(host, 'Share with tenant').click();
    });
    expect(api.share.mock.calls).toEqual([[{ ...revision, confirm_share: true }]]);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.textContent).toMatch(/revision changed/i);
    expect(host.querySelector('pre')!.textContent).toBe('Revised');
    expect(host.querySelector('input')!.checked).toBe(false);
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    await review();
    await click('Share with tenant');
    expect(api.share).toHaveBeenLastCalledWith({ ...replacement, confirm_share: true });
    expect(api.promote).not.toHaveBeenCalled();
  });

  it.each(['success', 'conflict'])('does not reuse a submitted revision if GET is stale after %s', async outcome => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [privateDraft] });
    if (outcome === 'conflict') api.share.mockRejectedValueOnce({ response: { status: 409 } });
    else api.share.mockResolvedValueOnce({ success: true, proposal_id: 'shared', etag: '"shared"' });
    const { host, review, click } = await showProposals();
    await review();
    await click('Share with tenant');
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.querySelector('input')!.checked).toBe(false);
    expect(host.querySelector('input')!.disabled).toBe(true);
    await click('Share with tenant');
    expect(api.share).toHaveBeenCalledTimes(1);
    expect(button(host, 'Promote')).toBeUndefined();
  });

  it.each([{ etag: '*' }, { proposal_id: '' }, { content: ' ' }])('blocks incomplete private drafts: %o', async fields => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [{ ...privateDraft, ...fields }] });
    const { host } = await showProposals();
    expect(button(host, 'Withdraw draft').disabled).toBe(true);
    expect(host.querySelector('input')!.disabled).toBe(true);
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    expect(button(host, 'Promote')).toBeUndefined();
  });

  it.each([{ ...update, private_draft: true }, { ...entry, private_draft: undefined }, { ...entry, private_draft: 'false' }])(
    'never shares or promotes a legacy update or unclassified draft ($private_draft)', async draft => {
      api.listProposed.mockResolvedValue({ ...list, proposed: [draft] });
      const { host } = await showProposals();
      expect(button(host, 'Share with tenant')).toBeUndefined();
      expect(button(host, 'Promote')).toBeUndefined();
    },
  );

  it('shows the exact inert draft, reason and sharing reminder before review', async () => {
    api.listProposed.mockResolvedValue(list);
    const { host, click } = await showProposals();
    const draft = host.querySelector('pre')!;
    expect(draft.textContent).toBe(entry.content);
    expect(draft.children).toHaveLength(0);
    expect(draft.tabIndex).toBe(0);
    expect(host.textContent).toContain(entry.reason);
    expect(host.querySelector('time')!.dateTime).toBe(entry.created_at);
    expect(host.querySelector('time')!.textContent).toBe(new Date(entry.created_at).toLocaleString());
    expect(host.textContent).toContain('Check for customer names, subscription IDs and other private details.');
    expect(button(host, 'Share with tenant')).toBeUndefined();
    expect(button(host, 'Promote').disabled).toBe(true);
    await click('Promote');
    expect(api.promote).not.toHaveBeenCalled();
  });

  it('preserves the exact proposed text, unified diff and original as inert keyboard regions', async () => {
    api.listProposed.mockResolvedValueOnce({ ...list, proposed: [update] }).mockResolvedValueOnce(empty);
    api.promote.mockResolvedValue({ success: true });
    const { host, review, click } = await showProposals();
    const texts = [...host.querySelectorAll('pre')];
    expect(texts.map(region => region.textContent)).toEqual([update.content, update.diff, update.base_content]);
    for (const region of texts) {
      expect(region.children).toHaveLength(0);
      expect(region.tabIndex).toBe(0);
      expect(region.getAttribute('aria-label')).toContain(entry.skill_name);
    }
    expect(host.textContent).toContain(update.base_hash);
    expect(host.querySelector('img, a')).toBeNull();
    expect(button(host, 'Promote').disabled).toBe(true);
    await review();
    await click('Promote');
    expect(api.promote.mock.calls).toEqual([[revision]]);
  });

  it.each([{ diff: '' }, { base_hash: null }, { base_content: undefined }])('blocks incomplete update: %o', async fields => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [{ ...update, ...fields }] });
    const { host } = await showProposals();
    expect(button(host, 'Promote').disabled).toBe(true);
    expect(button(host, 'Reject').disabled).toBe(true);
  });

  it.each([
    [{ can_manage: false }, /only skill administrators/i],
    [{ admins_configured: false, can_manage: false }, /SKILL_ADMINS is empty/],
    [{ admins_configured: false }, /SKILL_ADMINS is empty/],
    [{ admins_configured: undefined }, /permissions are unavailable/i],
    [{ can_manage: undefined }, /permissions are unavailable/i],
    [{ can_manage: 'true' }, /permissions are unavailable/i],
  ] as const)('shows a read-only review for %o', async (permissions, reason) => {
    api.listProposed.mockResolvedValue({ ...list, active: [active], ...permissions });
    const { host } = await showProposals();
    expect(host.textContent).toMatch(reason);
    expect(host.textContent).toContain('Active skills (1)');
    expect(host.querySelector('pre')!.textContent).toBe(entry.content);
    expect(host.querySelector('input')).toBeNull();
    expect([...host.querySelectorAll('button')].map(item => item.textContent)).toEqual([
      'Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh',
    ]);
  });

  it('reviews retirement separately from a pending update and explains built-in restoration before confirmation', async () => {
    api.listProposed.mockResolvedValueOnce({ ...list, active: [active], proposed: [update] })
      .mockResolvedValueOnce(empty);
    api.retire.mockResolvedValue({ success: true, status: 'deleted' });
    const { host, click } = await showProposals();
    expect(button(host, 'Confirm retirement')).toBeUndefined();
    expect(host.textContent).toContain('Built-in override');
    await click('Retire');
    expect(host.textContent).toContain(live.etag);
    expect(host.textContent).toContain(`Retiring this override restores the built-in version of ${live.skill_name}.`);
    await click('Cancel');
    expect(button(host, 'Confirm retirement')).toBeUndefined();
    expect(api.retire).not.toHaveBeenCalled();
    await click('Retire');
    await click('Confirm retirement');
    expect(api.retire.mock.calls).toEqual([[live]]);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('Retired cost-analysis.');
    expect(host.textContent).toContain('No active tenant skills.');
  });

  it('explains removal instead of restoration for a tenant-only skill', async () => {
    api.listProposed.mockResolvedValue({ ...empty, active: [{ ...active, builtin_override: false }] });
    const { host, click } = await showProposals();
    await click('Retire');
    expect(host.textContent).toContain(`Retiring ${live.skill_name} removes it from the tenant catalog.`);
    expect(host.textContent).not.toMatch(/built-in|override/i);
  });

  it.each([undefined, 'false'])('blocks retirement when override status is ambiguous: %s', async builtin_override => {
    api.listProposed.mockResolvedValue({ ...empty, active: [{ ...active, builtin_override }] });
    const { host } = await showProposals();
    expect(button(host, 'Retire').disabled).toBe(true);
    expect(host.textContent).toContain('override status unavailable');
  });

  it('cancels on Escape and requires a new review after an active revision changes', async () => {
    const next = { ...live, etag: '"active-v2"' };
    api.listProposed.mockResolvedValueOnce({ ...empty, active: [active] })
      .mockResolvedValueOnce({ ...empty, active: [{ ...active, ...next, approved_updates: 3 }] })
      .mockResolvedValueOnce(empty);
    api.retire.mockResolvedValue({ success: true });
    const { host, click } = await showProposals();
    await click('Retire');
    await act(async () => {
      const confirm = button(host, 'Confirm retirement');
      confirm.focus();
      confirm.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    });
    expect(document.activeElement).toBe(button(host, 'Retire'));
    await click('Retire');
    await click('Refresh');
    expect(button(host, 'Confirm retirement')).toBeUndefined();
    expect(api.retire).not.toHaveBeenCalled();
    await click('Retire');
    await click('Confirm retirement');
    expect(api.retire.mock.calls).toEqual([[next]]);
  });

  it.each([403, 409])('clears both lists on retirement error %s without retrying', async status => {
    api.listProposed.mockResolvedValueOnce({ ...list, active: [active] }).mockResolvedValueOnce(empty);
    api.retire.mockRejectedValue({ response: { status } });
    const { host, click } = await showProposals();
    await click('Retire');
    await click('Confirm retirement');
    expect(api.retire.mock.calls).toEqual([[live]]);
    expect(api.listProposed).toHaveBeenCalledTimes(status === 409 ? 2 : 1);
    expect(host.textContent).not.toContain(live.skill_name);
    expect(host.querySelector('[role="group"], pre, input')).toBeNull();
    expect(host.textContent).toMatch(status === 403 ? /access denied/i : /revision changed/i);
  });

  it.each([' * ', '', undefined])('blocks invalid active etag %s', async etag => {
    api.listProposed.mockResolvedValue({ ...empty, active: [{ ...active, etag }] });
    const { host, click } = await showProposals();
    expect(button(host, 'Retire').disabled).toBe(true);
    await click('Retire');
    expect(button(host, 'Confirm retirement')).toBeUndefined();
    expect(api.retire).not.toHaveBeenCalled();
  });

  it('blocks duplicate and competing decisions while retirement is pending', async () => {
    let finish!: () => void;
    api.listProposed.mockResolvedValueOnce({ ...list, active: [active] }).mockResolvedValueOnce(empty);
    api.retire.mockReturnValueOnce(new Promise(resolve => {
      finish = () => resolve({ success: true });
    }));
    const { host, click } = await showProposals();
    await click('Retire');
    await act(async () => {
      button(host, 'Confirm retirement').click();
      button(host, 'Confirm retirement').click();
      button(host, 'Reject').click();
    });
    expect(button(host, 'Refresh').disabled).toBe(true);
    expect(api.retire.mock.calls).toEqual([[live]]);
    expect(api.reject).not.toHaveBeenCalled();
    await act(async () => finish());
    expect(api.listProposed).toHaveBeenCalledTimes(2);
  });

  it.each(['promote', 'reject'] as const)('%s a manual proposal and refreshes the list', async action => {
    api.listProposed.mockResolvedValueOnce(list).mockResolvedValueOnce(empty);
    api[action].mockResolvedValue({ success: true });
    const { host, review, click } = await showProposals();
    expect(host.textContent).toContain('cost-analysis');
    expect(button(host, 'Author proposals (up to 5)')).toBeTruthy();
    expect(button(host, 'Rewrite underperforming (up to 5)')).toBeTruthy();
    expect(api.authorLatest).not.toHaveBeenCalled();
    expect(api.rewriteUnderperforming).not.toHaveBeenCalled();
    if (action === 'promote') await review();
    await click(action === 'promote' ? 'Promote' : 'Reject');
    expect(api[action].mock.calls).toEqual([[revision]]);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('No proposed skills awaiting review.');
  });

  it('keeps review local to one draft and clears it even on an unchanged refresh', async () => {
    const other = { ...entry, skill_name: 'other', proposal_id: 'draft-2' };
    api.listProposed.mockResolvedValue({ ...list, count: 2, proposed: [entry, other] });
    const { host, review, click } = await showProposals();
    const promotions = () => [...host.querySelectorAll('button')].filter(item => item.textContent === 'Promote');
    await review();
    expect(promotions().map(item => item.disabled)).toEqual([false, true]);
    await click('Refresh');
    expect(host.querySelector('input')!.checked).toBe(false);
    expect(promotions().map(item => item.disabled)).toEqual([true, true]);
  });

  it.each(['promote', 'reject'] as const)('reloads after a %s conflict without transferring approval', async action => {
    const replacement = { ...revision, proposal_id: 'draft-2', etag: '"v2"' };
    api.listProposed.mockResolvedValueOnce(list)
      .mockResolvedValueOnce({ ...list, proposed: [{ ...entry, ...replacement, content: 'Revised' }] })
      .mockResolvedValueOnce(empty);
    api[action].mockRejectedValueOnce({ response: { status: 409 } });
    const { host, review, click } = await showProposals();
    await review();
    await click(action === 'promote' ? 'Promote' : 'Reject');
    expect(api[action].mock.calls).toEqual([[revision]]);
    expect(host.textContent).toMatch(/decision was not applied.*review the latest/i);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.querySelector('pre')!.textContent).toBe('Revised');
    expect(host.querySelector('input')!.checked).toBe(false);
    expect(button(host, 'Promote').disabled).toBe(true);
    api.promote.mockResolvedValueOnce({ success: true });
    await review();
    await click('Promote');
    expect(api.promote).toHaveBeenLastCalledWith(replacement);
  });

  it('discards forbidden data and keeps it cleared if manual refresh fails', async () => {
    api.listProposed.mockResolvedValueOnce(list)
      .mockRejectedValueOnce(new Error('Offline'));
    api.promote.mockRejectedValueOnce({ response: { status: 403 } });
    const { host, review, click } = await showProposals();
    await review();
    await click('Promote');
    expect(api.listProposed).toHaveBeenCalledTimes(1);
    expect(host.textContent).toMatch(/access denied/i);
    expect(host.textContent).not.toContain(entry.reason);
    expect(host.querySelector('pre, input')).toBeNull();
    await click('Refresh');
    expect(host.textContent).toContain('Failed to load proposed skills: Offline');
    expect(host.querySelector('input')).toBeNull();
    expect(button(host, 'Promote')).toBeUndefined();
    expect(api.promote).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['withdraw', { response: { status: 503, data: { detail: { code: 'outcome_unknown' } } } }],
    ['share', new Error('offline')],
    ['promote', { response: { status: 502 } }],
    ['reject', { response: { status: 503, data: { detail: 'Skill persistence unavailable' } } }],
    ['retire', { response: { status: 500 } }],
  ] as const)('reconciles uncertain %s without replay or stale confirmation', async (action, error) => {
    const privateAction = action === 'withdraw' || action === 'share';
    api.listProposed.mockResolvedValue({ ...list, active: [active], proposed: [privateAction ? privateDraft : entry] });
    api[action].mockRejectedValueOnce(error);
    const { host, click, review } = await showProposals();
    if (action === 'share' || action === 'promote') await review();
    if (action === 'withdraw') await click('Withdraw draft');
    if (action === 'retire') await click('Retire');
    const labels = { withdraw: 'Confirm withdrawal', share: 'Share with tenant', promote: 'Promote', reject: 'Reject', retire: 'Confirm retirement' };
    await click(labels[action]);
    expect(host.textContent).toMatch(/outcome unknown.*may have been applied/i);
    expect(host.textContent).not.toMatch(/failed|not applied/i);
    expect(api[action]).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(button(host, 'Confirm withdrawal')).toBeUndefined();
    expect(button(host, 'Confirm retirement')).toBeUndefined();
    expect(host.querySelector('input')!.checked).toBe(false);
    const trigger = action === 'withdraw' ? 'Withdraw draft' : action === 'retire' ? 'Retire' : labels[action];
    expect(button(host, trigger).disabled).toBe(true);
  });

  it('reports definite API failures without reloading or retrying', async () => {
    api.listProposed.mockResolvedValue(list);
    api.reject.mockRejectedValueOnce({ response: { status: 400, data: { detail: 'Invalid skill' } } });
    const { host, click } = await showProposals();
    await click('Reject');
    expect(host.textContent).toContain('Reject failed: Invalid skill');
    expect(button(host, 'Reject')).toBeUndefined();
    expect(api.reject).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(1);
  });

  it.each([{ etag: '*' }, { proposal_id: undefined }, { content: '' }])('blocks incomplete drafts: %o', async fields => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [{ ...entry, ...fields }] });
    const { host } = await showProposals();
    expect(host.querySelector('input')!.disabled).toBe(true);
    expect(button(host, 'Promote').disabled).toBe(true);
    expect(button(host, 'Reject').disabled).toBe(true);
  });
});