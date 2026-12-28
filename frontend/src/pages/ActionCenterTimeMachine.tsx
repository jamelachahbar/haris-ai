import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, MessageBar, MessageBarBody, Spinner, Tooltip } from '@fluentui/react-components';
import { ArrowClockwise24Regular, ArrowLeft24Regular, ArrowRight24Regular, Checkmark24Regular, Dismiss24Regular, FullScreenMaximize24Regular, FullScreenMinimize24Regular, Pause24Regular, Play24Regular, Layer24Regular, Sparkle24Regular, ShieldCheckmark24Regular } from '@fluentui/react-icons';
import { gsap } from 'gsap';
import { createPortal } from 'react-dom';
import { ledgerApi, errorMessage, isUnavailable, type ResourceTimelinePage } from '../api/harnessApi';
import { useAuth } from '../contexts/AuthContext';
import { recordedActionEvents, type RecordedActionEvent, type TimelineKind } from '../utils/actionTimeline';
import './ActionCenterTimeMachine.css';

const DAY = 86_400_000;
const WINDOW_DAYS = 7;
const MAX_TIMELINE_PAGES = 100;
const icons = { Proposed: Sparkle24Regular, Approved: Checkmark24Regular, 'Approval withdrawn': Dismiss24Regular, Executed: Play24Regular, 'External handoff': ShieldCheckmark24Regular, Measured: ShieldCheckmark24Regular, Rejected: Dismiss24Regular };
const kinds: TimelineKind[] = ['Proposed', 'Approved', 'Approval withdrawn', 'Executed', 'External handoff', 'Measured', 'Rejected'];
const kindClass = (kind: TimelineKind) => kind.toLowerCase().replace(/[^a-z0-9]+/g, '-');
const utc = (time: number) => new Date(time).toISOString().replace('T', ' ').replace('.000Z', ' UTC');
const humanize = (value: string) => value.replace(/[_-]+/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase()).replace(/^Vm\b/, 'VM');
const dateLabel = (time: number) => new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' }).format(time);
const timeLabel = (time: number) => new Date(time).toISOString().slice(11, 19) + ' UTC';
const dayLabel = (time: number) => ['weekday', 'month'].map(part => new Intl.DateTimeFormat('en-GB', { [part]: 'short', timeZone: 'UTC' }).format(time)).join(' ');

function Configuration({ value }: { value: unknown }) {
  const fields: { name: string; value: string }[] = [];
  const collect = (item: unknown, path: string) => {
    if (item && typeof item === 'object' && !Array.isArray(item)) {
      for (const [key, child] of Object.entries(item)) collect(child, path ? `${path} / ${humanize(key)}` : humanize(key));
    } else fields.push({ name: path || 'Value', value: item == null ? 'Not recorded' : typeof item === 'object' ? JSON.stringify(item) : String(item) });
  };
  collect(value, '');
  return <dl>{fields.length ? fields.map(field => <div key={field.name}><dt>{field.name}</dt><dd>{field.value}</dd></div>) : <div><dd>Not recorded</dd></div>}</dl>;
}

export default function ActionCenterTimeMachine({ active = true, refreshVersion = 0 }: { active?: boolean; refreshVersion?: number }) {
  const { user, signedInWithEntra } = useAuth();
  const identity = JSON.stringify([user?.user_id, user?.tenant_id, user?.username, signedInWithEntra]);
  return <TimeMachineContent key={identity} active={active} refreshVersion={refreshVersion} />;
}

function EventIcon({ kind }: { kind: TimelineKind }) {
  const Icon = icons[kind];
  return <Icon aria-hidden="true" />;
}

function Evidence({ event }: { event: RecordedActionEvent }) {
  const record = event.source.record;
  return <div className="time-machine-evidence" aria-label="Selected recorded event">
    <h3>{event.kind} <span>{event.resource.split('/').at(-1)}</span></h3>
    <p>{event.time === null ? 'Event time unknown; no inferred order.' : utc(event.time)}</p>
    <p className="time-machine-action-reference">Action: {event.action}</p>
    {event.kind === 'Measured' && <p>Raw measurement, not proven savings or confirmed ROI. Attribution: {String(record.attribution_status ?? 'not evaluated')}. Linked action: {event.source.linked_action_state}.</p>}
    {event.source.kind === 'proposal' && <>
      <div className="time-machine-config">
        <div><h4>Before <span>Recorded current payload</span></h4><Configuration value={record.current} /></div>
        <div><h4>After <span>Proposed payload</span></h4><Configuration value={record.proposed} /></div>
      </div>
    </>}
    {event.source.conflicts.length > 0 && <ul aria-label="Measurement conflict references">{event.source.conflicts.map(conflict => <li key={conflict.action_id}>{conflict.action_id}: {conflict.resolution === 'available' ? 'Available' : 'Not resolved'} {conflict.reason}</li>)}</ul>}
    <details><summary>Original recorded evidence</summary><p className="time-machine-resource">{event.resource}</p><p>Action ID: {event.action}</p><p>Proposal payload evidence only; not a historical full resource snapshot or proof of the applied configuration.</p><pre>{JSON.stringify(event.evidence, null, 2)}</pre></details>
  </div>;
}

function TimeMachineContent({ active, refreshVersion }: { active: boolean; refreshVersion: number }) {
  const [pages, setPages] = useState<ResourceTimelinePage[]>([]);
  const [loading, setLoading] = useState(false);
  const [issue, setIssue] = useState<{ message: string; retryCursor: string | null; partial: boolean } | null>(null);
  const [index, setIndex] = useState(0);
  const [snapshotDay, setSnapshotDay] = useState<number | null>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [playing, setPlaying] = useState(false);
  const [expandedCluster, setExpandedCluster] = useState<string | null>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const fullscreenRef = useRef<HTMLElement>(null);
  const fullscreenHost = useRef<HTMLElement | null>(null);
  const generation = useRef(0);
  const busy = useRef(false);
  const scope = useRef<ResourceTimelinePage | null>(null);
  const cursors = useRef(new Set<string>());
  const pagesRef = useRef<ResourceTimelinePage[]>([]);
  const cutoffRef = useRef<number | undefined>(undefined);
  const currentIndex = useRef(index);
  currentIndex.current = index;

  const load = useCallback(async (startCursor?: string, reset = false, preserveView = false) => {
    const anchor = preserveView ? cutoffRef.current : undefined;
    if (reset) {
      generation.current += 1;
      busy.current = false;
      scope.current = null;
      cursors.current.clear();
      pagesRef.current = [];
      setPages([]);
      setPlaying(false);
      if (!preserveView) {
        setSelectedKey(null);
        setExpandedCluster(null);
        setSnapshotDay(null);
        setIndex(0);
      }
    }
    if (busy.current) return;
    const requestGeneration = generation.current;
    busy.current = true;
    setLoading(true);
    setIssue(null);
    let cursor = startCursor;
    let loaded = pagesRef.current;
    while (generation.current === requestGeneration) {
      if (loaded.length >= MAX_TIMELINE_PAGES) {
        setIssue({ message: `Automatic history loading stopped after ${MAX_TIMELINE_PAGES} pages to prevent runaway pagination.`, retryCursor: null, partial: loaded.length > 0 });
        break;
      }
      try {
        const page = await ledgerApi.resourceTimeline(cursor);
        if (generation.current !== requestGeneration) return;
        const valid = typeof page.owner_id === 'string' && page.owner_id.length > 0 &&
          ((page.visibility_scope === 'owner_only' && page.tenant_id === null) ||
            (page.visibility_scope === 'owner_and_tenant' && typeof page.tenant_id === 'string' && page.tenant_id.length > 0));
        if (!valid) throw new Error('Timeline response has missing or invalid visibility scope.');
        const previous = scope.current;
        if (previous && (previous.owner_id !== page.owner_id || previous.tenant_id !== page.tenant_id || previous.visibility_scope !== page.visibility_scope)) {
          throw new Error('Timeline visibility scope changed between pages. Refresh to reload.');
        }
        scope.current = page;
        if (cursor) cursors.current.add(cursor);
        loaded = [...loaded, page];
        pagesRef.current = loaded;
        setPages(loaded);
        setPlaying(false);
        if (anchor === undefined) setIndex(Number.MAX_SAFE_INTEGER);
        else {
          const loadedTimes = [...new Set(recordedActionEvents(loaded).flatMap(event => event.time === null ? [] : [event.time]))];
          const afterAnchor = loadedTimes.findIndex(time => time > anchor);
          setIndex(afterAnchor < 0 ? Math.max(0, loadedTimes.length - 1) : Math.max(0, afterAnchor - 1));
        }
        const nextCursor = page.next_cursor ?? undefined;
        if (!nextCursor) break;
        if (nextCursor === cursor || cursors.current.has(nextCursor)) {
          setIssue({ message: 'Timeline cursor repeated. Loaded history is partial; refresh to reload safely.', retryCursor: null, partial: true });
          break;
        }
        cursor = nextCursor;
      } catch (failure) {
        if (generation.current !== requestGeneration) return;
        setIssue({
          message: isUnavailable(failure) ? 'Recorded history is unavailable on this backend. Existing actions remain available.' : errorMessage(failure),
          retryCursor: cursor ?? null,
          partial: loaded.length > 0,
        });
        break;
      }
    }
    if (generation.current === requestGeneration) {
      if (!preserveView) setSnapshotDay(null);
      busy.current = false;
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(undefined, true, refreshVersion > 0); return () => { generation.current += 1; busy.current = false; }; }, [load, refreshVersion]);
  useEffect(() => {
    if (!active) { setPlaying(false); setFullscreen(false); }
  }, [active]);
  useEffect(() => {
    if (!fullscreen) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setFullscreen(false);
        return;
      }
      if (event.key !== 'Tab') return;
      const root = fullscreenRef.current;
      if (!root) return;
      const focusable = [...root.querySelectorAll<HTMLElement>('button:not([disabled]), input:not([disabled]), summary, [tabindex]:not([tabindex="-1"])')]
        .filter(element => {
          if (element.hasAttribute('hidden') || element.closest('[hidden]')) return false;
          const rect = element.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0;
        });
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable.at(-1)!;
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    };
    document.addEventListener('keydown', onKeyDown);
    let restoreFrame = 0;
    const focusFrame = requestAnimationFrame(() => fullscreenRef.current?.querySelector<HTMLElement>('[aria-label="Exit timeline fullscreen"]')?.focus());
    return () => {
      document.body.style.overflow = previousOverflow;
      document.removeEventListener('keydown', onKeyDown);
      cancelAnimationFrame(focusFrame);
      cancelAnimationFrame(restoreFrame);
      restoreFrame = requestAnimationFrame(() => {
        const opener = document.querySelector<HTMLElement>('[aria-label="Open timeline fullscreen"]');
        if (opener?.isConnected) opener.focus();
      });
    };
  }, [fullscreen]);
  useEffect(() => {
    const media = window.matchMedia('(prefers-reduced-motion: reduce)');
    const change = () => setPlaying(false);
    const hide = () => { if (document.hidden) setPlaying(false); };
    media.addEventListener('change', change);
    document.addEventListener('visibilitychange', hide);
    return () => { media.removeEventListener('change', change); document.removeEventListener('visibilitychange', hide); };
  }, []);

  const events = useMemo(() => recordedActionEvents(pages), [pages]);
  const invalidRecords = [...new Map(pages.flatMap(page => page.invalid_resources).map(item => [`${item.entry.kind}:${String(item.entry.record.id)}`, item])).values()];
  const dated = useMemo(() => events.filter(event => event.time !== null), [events]);
  const unknown = events.filter(event => event.time === null);
  const times = useMemo(() => [...new Set(dated.map(event => event.time!))], [dated]);
  const position = Math.min(Math.floor(index), Math.max(0, times.length - 1));
  const cutoff = times[position];
  const selected = events.find(event => event.key === selectedKey) ?? dated.find(event => event.time === cutoff);
  const firstDay = times.length ? Math.floor(times[0] / DAY) * DAY : 0;
  const lastDay = times.length ? Math.floor(times.at(-1)! / DAY) * DAY : 0;
  const todayDay = Math.floor(Date.now() / DAY) * DAY;
  const rangeLastDay = times.length ? Math.max(lastDay, todayDay) : todayDay;
  const totalDays = times.length ? Math.round((rangeLastDay - firstDay) / DAY) + 1 : 0;
  const nextTime = times[Math.min(position + 1, times.length - 1)];
  const fraction = Math.min(1, Math.max(0, index - position));
  const playbackTime = cutoff === undefined ? undefined : cutoff + (nextTime - cutoff) * fraction;
  const selectedDay = snapshotDay ?? (playbackTime === undefined ? 0 : Math.floor(playbackTime / DAY) * DAY);
  const visibleDayCount = Math.min(WINDOW_DAYS, totalDays);
  const latestWindowStart = Math.max(firstDay, rangeLastDay - (WINDOW_DAYS - 1) * DAY);
  const windowStart = totalDays <= WINDOW_DAYS
    ? firstDay
    : Math.max(firstDay, Math.min(latestWindowStart, selectedDay - Math.floor(WINDOW_DAYS / 2) * DAY));
  const visibleDays = Array.from({ length: visibleDayCount }, (_, day) => windowStart + day * DAY);
  const windowEnd = windowStart + Math.max(1, visibleDayCount) * DAY;
  const cutoffTime = snapshotDay === null ? playbackTime : snapshotDay + DAY - 1;
  cutoffRef.current = cutoffTime;
  const percent = (time: number) => Math.min(100, Math.max(0, (time - windowStart) / Math.max(DAY, windowEnd - windowStart) * 100));
  const cutoffPercent = cutoffTime === undefined ? 0 : percent(cutoffTime);
  const lanes = useMemo(() => {
    const result = new Map<string, RecordedActionEvent[]>();
    for (const event of dated) {
      const lane = `${event.scopeKind}:${event.resource.toLowerCase()}`;
      const laneEvents = result.get(lane);
      if (laneEvents) laneEvents.push(event);
      else result.set(lane, [event]);
    }
    return result;
  }, [dated]);
  const laneGroups = useMemo(() => {
    const result = new Map<string, RecordedActionEvent[][]>();
    for (const [lane, laneEvents] of lanes) {
      const groups: RecordedActionEvent[][] = [];
      for (const event of laneEvents) {
        if (event.time! < windowStart || event.time! >= windowEnd) continue;
        const previous = groups.at(-1);
        if (previous && Math.floor(previous[0].time! / DAY) === Math.floor(event.time! / DAY)) previous.push(event);
        else groups.push([event]);
      }
      result.set(lane, groups);
    }
    return result;
  }, [lanes, windowEnd, windowStart]);
  const visibleLanes = [...lanes].filter(([lane]) => laneGroups.get(lane)!.length > 0);
  const expandedEvents = [...laneGroups.values()].flat().find(group => group.length > 1 &&
    (playing ? group.some(event => event.key === selected?.key) : group[0].key === expandedCluster));

  useEffect(() => {
    if (!active) return;
    const track = fullscreenRef.current?.querySelector<HTMLElement>('.time-machine-track');
    const focus = track?.querySelector<HTMLElement>('.time-machine-event[aria-pressed="true"]')
      ?? track?.querySelector<HTMLElement>('.time-machine-selected-day');
    if (!track || !focus || !track.clientWidth) return;
    const trackRect = track.getBoundingClientRect();
    const focusRect = focus.getBoundingClientRect();
    const labelWidth = track.querySelector('.time-machine-ticks > span')?.getBoundingClientRect().width ?? 0;
    const visibleStart = trackRect.left + labelWidth;
    if (focusRect.left < visibleStart + 16 || focusRect.right > trackRect.right - 16) {
      track.scrollLeft += (focusRect.left + focusRect.right) / 2 - (visibleStart + trackRect.right) / 2;
    }
  }, [active, fullscreen, selectedDay, selected?.key]);

  useEffect(() => {
    if (!playing || times.length < 2 || document.hidden) return;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduced) {
      setPlaying(false);
      setSnapshotDay(null);
      setIndex(times.length - 1);
      setSelectedKey(null);
      return;
    }
    const driver = { index: Math.min(currentIndex.current, times.length - 1) };
    const tween = gsap.to(driver, { index: times.length - 1, duration: Math.max(1, times.length - 1 - driver.index) * 1.2, ease: 'none',
      onUpdate: () => { setIndex(driver.index); setSelectedKey(null); },
      onComplete: () => { setIndex(times.length - 1); setPlaying(false); },
    });
    return () => { tween.kill(); };
  }, [playing, times.length]);

  const seek = (next: number) => {
    setPlaying(false);
    setSnapshotDay(null);
    setIndex(next);
    setSelectedKey(null);
    setExpandedCluster(null);
  };
  const choose = (event: RecordedActionEvent) => {
    setPlaying(false);
    setSelectedKey(event.key);
    if (event.time !== null) { setSnapshotDay(null); setIndex(times.indexOf(event.time)); }
  };
  const chooseDay = (day: number) => {
    let lastTimeOnOrBeforeDay = -1;
    for (let timeIndex = times.length - 1; timeIndex >= 0; timeIndex -= 1) {
      if (times[timeIndex] < day + DAY) { lastTimeOnOrBeforeDay = timeIndex; break; }
    }
    setPlaying(false);
    setSnapshotDay(day);
    setSelectedKey(null);
    setExpandedCluster(null);
    if (lastTimeOnOrBeforeDay >= 0) setIndex(lastTimeOnOrBeforeDay);
  };
  const togglePlayback = () => {
    if (playing) { setPlaying(false); return; }
    if (snapshotDay !== null && cutoff !== undefined && nextTime > cutoff) {
      setIndex(position + Math.min(1, (snapshotDay + DAY - 1 - cutoff) / (nextTime - cutoff)));
    }
    setSnapshotDay(null);
    setSelectedKey(null);
    setPlaying(true);
  };
  const machine = <section ref={fullscreenRef} className={`action-time-machine${fullscreen ? ' time-machine-fullscreen' : ''}`} aria-label="Action time machine" role={fullscreen ? 'dialog' : 'region'} aria-modal={fullscreen ? true : undefined}>
    <div className="time-machine-heading"><div><h2>Action time machine</h2><p>Explore recorded actions. Replay is read-only and never changes Azure resources.</p></div><div className="time-machine-heading-actions"><Tooltip content="Refresh recorded history" relationship="label"><Button appearance="subtle" icon={<ArrowClockwise24Regular />} aria-label="Refresh recorded history" onClick={() => void load(undefined, true)} /></Tooltip><Tooltip content={fullscreen ? 'Exit fullscreen timeline' : 'Open timeline fullscreen'} relationship="label"><Button appearance="subtle" icon={fullscreen ? <FullScreenMinimize24Regular /> : <FullScreenMaximize24Regular />} aria-label={fullscreen ? 'Exit timeline fullscreen' : 'Open timeline fullscreen'} aria-pressed={fullscreen} onClick={() => {
      if (!fullscreen) fullscreenHost.current = fullscreenRef.current?.closest<HTMLElement>('.fui-FluentProvider') ?? document.body;
      setFullscreen(value => !value);
    }} /></Tooltip></div></div>
    {issue && <MessageBar intent="warning"><MessageBarBody>{issue.partial && <strong>Partial history. </strong>}{issue.message}{issue.retryCursor && <Button appearance="transparent" disabled={loading} onClick={() => void load(issue.retryCursor ?? undefined)}>Retry remaining history</Button>}</MessageBarBody></MessageBar>}
    <div className="time-machine-controls">
      <div className="time-machine-date"><span>Timeline position</span><strong>{times.length ? dateLabel(selectedDay) : 'No dated records'}</strong>{cutoffTime !== undefined && <time dateTime={new Date(cutoffTime).toISOString()}>{snapshotDay === null ? timeLabel(cutoffTime) : 'End of selected UTC day'}</time>}</div>
      <div className="time-machine-buttons">
        <label className="time-machine-jump">Jump to date<input type="date" aria-label="Jump to UTC date" min={times.length ? new Date(firstDay).toISOString().slice(0, 10) : undefined} max={new Date(rangeLastDay).toISOString().slice(0, 10)} value={times.length ? new Date(selectedDay).toISOString().slice(0, 10) : ''} disabled={!times.length} onChange={event => {
          const day = Date.parse(`${event.target.value}T00:00:00Z`);
          if (Number.isFinite(day) && day >= firstDay && day <= rangeLastDay) chooseDay(day);
        }} /></label>
        <Button icon={<ArrowLeft24Regular />} aria-label="Previous day" disabled={!times.length || selectedDay <= firstDay} onClick={() => chooseDay(selectedDay - DAY)}><span className="time-machine-day-step-label">Previous day</span></Button>
        <Button icon={<ArrowRight24Regular />} aria-label="Next day" disabled={!times.length || selectedDay >= rangeLastDay} onClick={() => chooseDay(selectedDay + DAY)}><span className="time-machine-day-step-label">Next day</span></Button>
        <Tooltip content={playing ? 'Pause replay' : 'Play replay'} relationship="label"><Button icon={playing ? <Pause24Regular /> : <Play24Regular />} disabled={times.length < 2 || (!playing && position === times.length - 1)} aria-label={playing ? 'Pause local replay' : 'Play local replay'} onClick={togglePlayback} /></Tooltip>
        <Tooltip content="Replay from beginning" relationship="label"><Button icon={<ArrowClockwise24Regular />} aria-label="Replay" disabled={playing || times.length < 2} onClick={() => {
          setSnapshotDay(null);
          setSelectedKey(null);
          if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) { setIndex(times.length - 1); setPlaying(false); }
          else { setIndex(0); setPlaying(true); }
        }} /></Tooltip>
        <Button icon={<ArrowRight24Regular />} disabled={!times.length} onClick={() => seek(times.length - 1)}>Latest recorded</Button><Button disabled={!times.length || selectedDay === todayDay} onClick={() => chooseDay(todayDay)}>Today</Button>
      </div>
    </div>
    {times.length > 0 && <p className="time-machine-range-context">Latest recorded event: {dateLabel(lastDay)} <span>Today (UTC): {dateLabel(todayDay)}</span></p>}
    <details className="time-machine-key"><summary>Event key</summary><div className="time-machine-legend" aria-label="Event legend">{kinds.map(kind => <span className={`time-machine-${kindClass(kind)}`} key={kind}><EventIcon kind={kind} />{kind === 'Measured' ? 'Measured (not proven savings)' : kind === 'External handoff' ? 'External handoff (acknowledged, not purchased)' : kind}</span>)}<span>Dimmed: later recorded events</span></div></details>
    {dated.length > 0 && <div className="time-machine-track" tabIndex={0} role="region" aria-label="Scrollable recorded timeline" onWheel={() => setPlaying(false)}>
      <div className="time-machine-grid">
        <div className="time-machine-ticks"><span>{visibleDays.length ? `${dateLabel(visibleDays[0])} - ${dateLabel(visibleDays.at(-1)!)}` : ''}</span><div className="time-machine-calendar" aria-label="Seven-day history window" style={{ gridTemplateColumns: `repeat(${visibleDays.length}, minmax(0, 1fr))` }}>{visibleDays.map(day => <button type="button" key={day} className={day === selectedDay ? 'time-machine-selected-day' : undefined} aria-label={`Select ${dateLabel(day)}`} aria-pressed={day === selectedDay} onClick={() => chooseDay(day)}><time dateTime={new Date(day).toISOString()}><strong>{new Date(day).getUTCDate()}</strong><span>{day === todayDay ? 'Today' : dayLabel(day)}</span></time></button>)}</div></div>
        {visibleLanes.map(([lane, laneEvents]) => {
          const groups = laneGroups.get(lane)!;
          const placed = groups.map(group => ({ event: group[0], group, left: percent(group.length > 1 ? Math.floor(group[0].time! / DAY) * DAY + DAY / 2 : group[0].time!) }));
          const start = placed[0]?.left;
          const end = placed.at(-1)?.left;
          const progress = start === undefined || end === undefined ? 0 : Math.max(start, Math.min(end, cutoffPercent));
          const actionCount = new Set(laneEvents.map(event => event.action)).size;
          return <div className="time-machine-lane" key={lane}>
            <div className="time-machine-lane-label" title={`${laneEvents[0].resource}\nAction IDs: ${[...new Set(laneEvents.map(event => event.action))].join(', ')}`}><Layer24Regular className="time-machine-lane-icon" aria-hidden="true" /><strong className="time-machine-resource-name">{laneEvents[0].resource.split('/').at(-1)}</strong><span>{laneEvents[0].scopeKind === 'subscription' ? 'Subscription scope' : 'Resource scope'} · {actionCount} recorded action{actionCount === 1 ? '' : 's'}</span></div>
            <div className="time-machine-lane-events">{visibleDays.map(day => <span key={day} className="time-machine-dayline" style={{ left: `${percent(day)}%` }} />)}<span className="time-machine-cutoff" style={{ left: `${cutoffPercent}%` }} />{start !== undefined && end !== undefined && end > start && <><span className="time-machine-path time-machine-path-progress" style={{ left: `${start}%`, width: `${progress - start}%` }} /><span className="time-machine-path time-machine-path-later" style={{ left: `${progress}%`, width: `${end - progress}%` }} /></>}{placed.map(({ event, group, left }) => <Tooltip key={event.key} content={group.length > 1 ? `${group.length} recorded events on ${dateLabel(event.time!)}` : `${event.kind} ${utc(event.time!)}`} relationship="label">
              <button type="button" data-event-key={group.find(item => item.key === selected?.key)?.key ?? event.key} className={`time-machine-event time-machine-${kindClass(event.kind)}${cutoffTime !== undefined && event.time! > cutoffTime ? ' time-machine-later' : ''}`} style={{ left: `${left}%` }} aria-label={group.length > 1 ? `${group.length} events ${event.action} ${dateLabel(event.time!)}` : `${event.kind} ${event.action} ${utc(event.time!)}`} aria-expanded={group.length > 1 ? expandedEvents === group : undefined} aria-pressed={group.some(item => item.key === selected?.key)} onClick={() => { if (group.length > 1) { setPlaying(false); setExpandedCluster(expandedCluster === event.key ? null : event.key); } else choose(event); }}><span className="time-machine-event-kind">{group.length > 1 ? `${group.length} events` : event.kind}</span>{group.length > 1 ? <strong>{group.length}</strong> : <EventIcon kind={event.kind} />}<time className="time-machine-event-time" dateTime={new Date(event.time!).toISOString()}>{group.length > 1 ? dayLabel(event.time!) : timeLabel(event.time!)}</time></button>
            </Tooltip>)}</div>
          </div>;
        })}
      </div>
    </div>}
    {dated.length > 0 && visibleLanes.length === 0 && <div className="time-machine-empty-window"><p>No recorded events in this seven-day UTC window.</p><Button onClick={() => seek(times.length - 1)}>Back to latest activity</Button></div>}
    <div className="time-machine-slider"><div><span>{times.length ? dateLabel(firstDay) : 'Start'}</span><span>{times.length ? `Today · ${dateLabel(todayDay)}` : 'End'}</span></div><input className="time-machine-range" type="range" aria-label="Recorded event cutoff" aria-valuetext={selectedDay ? dateLabel(selectedDay) : 'No dated records'} min={0} max={Math.max(0, totalDays - 1)} step={1} value={selectedDay && times.length ? Math.round((selectedDay - firstDay) / DAY) : 0} disabled={!times.length} onChange={event => chooseDay(firstDay + Number(event.target.value) * DAY)} /></div>
    {expandedEvents && <div className="time-machine-cluster-panel" role="region" aria-label="Selected day events"><h3>{dateLabel(expandedEvents[0].time!)}</h3><ul className="time-machine-cluster" aria-label="Recorded events in selected day">{expandedEvents.map(event => <li key={event.key}><button type="button" aria-pressed={event.key === selected?.key} aria-label={`${event.kind} ${event.action} ${utc(event.time!)}`} onClick={() => choose(event)}><EventIcon kind={event.kind} /><span>{event.kind}</span><time dateTime={new Date(event.time!).toISOString()}>{timeLabel(event.time!)}</time></button></li>)}</ul></div>}
    {selected && <><p className="time-machine-evidence-caption">{selected.time !== null && snapshotDay !== null && Math.floor(selected.time / DAY) * DAY < snapshotDay ? 'Last recorded event before selected day' : 'Selected recorded event'}</p><Evidence key={selected.key} event={selected} /></>}
    <details className="time-machine-coverage"><summary>History scope and limitations</summary><p>{pages[0]?.visibility_scope === 'owner_only' ? 'Owner-only tenantless history; tenant-scoped records excluded.' : pages.length ? 'Owner-visible history within your tenant.' : 'Owner history coverage not yet available.'} Partial history, not resource-wide. Resource incarnation unknown. Seven-day windows use equal-width UTC days. Nearby events are clustered within their day; expand a cluster for exact recorded timestamps.</p></details>
    {unknown.length > 0 && <details className="time-machine-unknown"><summary>Unknown event times ({unknown.length}; no inferred order)</summary><ul>{unknown.map(event => <li key={event.key}><button type="button" onClick={() => choose(event)}>{event.kind}: {event.action}</button></li>)}</ul></details>}
    {invalidRecords.length > 0 && <details className="time-machine-diagnostics"><summary>Ungrouped or invalid target records ({invalidRecords.length})</summary><p>Explicit recorded events for ungrouped or invalid targets are visualized in the diagnostic lane. Original recorded evidence remains available for inspection.</p>{invalidRecords.map(item => <details key={`${item.entry.kind}:${String(item.entry.record.id)}`}><summary>{String(item.entry.record.id)}</summary><pre>{JSON.stringify(item.entry.record, null, 2)}</pre></details>)}</details>}
    {loading && <Spinner size="small" label="Loading recorded history..." />}
    {!loading && !issue && !events.length && <p>No recorded events in loaded owner history.</p>}
    <div className="time-machine-paging">{pages.length > 0 && <span>{pages.length} page(s) loaded automatically. {issue ? 'Coverage may be partial.' : 'End of owner-visible pages; completeness remains unknown.'}</span>}</div>
  </section>;
  return fullscreen ? createPortal(machine, fullscreenHost.current ?? document.body) : machine;
}