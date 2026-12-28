import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Button, Spinner, Tooltip } from '@fluentui/react-components';
import { ArrowClockwise24Regular, Chat24Regular, Play24Regular } from '@fluentui/react-icons';
import {
  errorMessage,
  fetchDemoMode,
  insightsApi,
  jobsApi,
  isUnavailable,
  setChatPrefill,
  type Insight,
  type JobRunDispatch,
  type JobRunStatus,
} from '../api/harnessApi';
import './Panels.css';
import './HarnessPanels.css';
import UpdatedReportButton from '../components/UpdatedReportButton';
import DigestStatusBar, { type DigestNotice } from '../components/DigestStatusBar';
import InsightsList from '../components/InsightsList';
import { digestFailure } from '../utils/weeklyDigest';
import { digestDiscussion, reportVersion } from '../utils/insightFilters';
import { useAuth } from '../contexts/AuthContext';

function formatRelative(value?: string): string {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  const diffMs = date.getTime() - Date.now();
  const absMs = Math.abs(diffMs);
  const units: { unit: Intl.RelativeTimeFormatUnit; ms: number }[] = [
    { unit: 'day', ms: 86_400_000 },
    { unit: 'hour', ms: 3_600_000 },
    { unit: 'minute', ms: 60_000 },
  ];
  const match = units.find((item) => absMs >= item.ms);
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });
  if (!match) return rtf.format(0, 'minute');
  return rtf.format(Math.round(diffMs / match.ms), match.unit);
}

function truncate(value: string, maxLength: number): string {
  if (value.length <= maxLength) return value;
  return `${value.slice(0, maxLength - 1)}…`;
}

function describeRunFailure(run: JobRunStatus): string {
  return digestFailure([run.error?.code, run.error?.message].filter(Boolean).join(' '));
}

function noticeKey(notice: DigestNotice, run: JobRunStatus | null): string {
  return [notice.kind, notice.text, run?.run_id, run?.status].join('|');
}

export default function InsightsPanel() {
  const { user, signedInWithEntra, sessionExpired } = useAuth();
  const owner = user && !sessionExpired ? `${signedInWithEntra ? 'entra' : 'password'}:${String(user.tenant_id ?? 'default')}:${String(user.user_id ?? user.username)}` : '';
  return owner ? <InsightsPanelContent key={owner} owner={owner} /> : null;
}

function InsightsPanelContent({ owner }: { owner: string }) {
  const [items, setItems] = useState<Insight[]>([]);
  const [weeklyReport, setWeeklyReport] = useState<Insight | null>(null);
  const [completedReport, setCompletedReport] = useState<Insight | null>(null);
  const readVersion = useRef(0);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [digestRun, setDigestRun] = useState<JobRunStatus | null>(null);
  const [digestStarting, setDigestStarting] = useState(false);
  const [digestPollFailures, setDigestPollFailures] = useState(0);
  const [digestNotice, setDigestNotice] = useState<DigestNotice | null>(null);
  const [dismissedNotice, setDismissedNotice] = useState<string | null>(null);
  const [demoMode, setDemoMode] = useState(false);
  const refreshInFlight = useRef(false);
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const targetId = searchParams.get('insightId');
  const targetVersion = Number(searchParams.get('reportVersion'));
  const [target, setTarget] = useState<{ owner: string; insight: Insight } | null>(null);
  const [targetError, setTargetError] = useState<string | null>(null);
  const targetRef = useRef<HTMLDivElement>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; readVersion.current += 1; };
  }, []);
  useEffect(() => {
    setTarget(null);
    setTargetError(null);
    if (!targetId || !owner) return;
    if (!Number.isInteger(targetVersion) || targetVersion < 1) {
      setTargetError('Invalid saved report reference.');
      return;
    }
    const controller = new AbortController();
    let alive = true;
    void insightsApi.get(targetId, targetVersion, controller.signal).then(insight => {
      if (alive) setTarget({ owner, insight });
    }).catch(() => {
      if (alive) setTargetError('This saved report could not be opened. It may be unavailable or its version no longer matches.');
    });
    return () => { alive = false; controller.abort(); };
  }, [owner, targetId, targetVersion]);
  const exactTarget = target?.owner === owner && target.insight.id === targetId && reportVersion(target.insight) === targetVersion ? target.insight : null;
  const savedItems = useMemo(() => {
    const reports = new Map(items.map(item => [item.id, item]));
    for (const report of [weeklyReport, completedReport]) {
      if (!report) continue;
      const current = reports.get(report.id);
      if (!current || reportVersion(report) >= reportVersion(current)) reports.set(report.id, report);
    }
    return [...reports.values()].sort((first, second) => (Date.parse(second.created_at ?? '') || 0) - (Date.parse(first.created_at ?? '') || 0));
  }, [items, weeklyReport, completedReport]);
  const displayItems = useMemo(() => exactTarget
    ? [exactTarget, ...savedItems.filter(item => item.id !== exactTarget.id)]
    : savedItems, [exactTarget, savedItems]);
  useEffect(() => {
    if (!exactTarget) return;
    targetRef.current?.scrollIntoView?.({ block: 'start' });
    targetRef.current?.querySelector('summary')?.focus();
  }, [exactTarget]);

  useEffect(() => {
    let alive = true;
    void fetchDemoMode().then((on) => {
      if (alive) setDemoMode(on);
    });
    return () => {
      alive = false;
    };
  }, []);

  const refresh = useCallback(async (insightId?: string) => {
    if (!alive.current) return;
    const request = ++readVersion.current;
    setLoading(true);
    setUnavailable(false);
    setError(null);
    const [inbox, weekly, completed] = await Promise.allSettled([
      insightsApi.list(50),
      insightsApi.latestWeeklyDigest(),
      insightId ? insightsApi.get(insightId) : Promise.resolve(null),
    ]);
    if (!alive.current || request !== readVersion.current) return;
    if (inbox.status === 'fulfilled') setItems(inbox.value);
    if (weekly.status === 'fulfilled') setWeeklyReport(weekly.value);
    if (completed.status === 'fulfilled' && insightId) setCompletedReport(completed.value);
    const failures = [inbox, weekly, completed].filter(result => result.status === 'rejected');
    if (failures.length) {
      setError(`Report refresh incomplete: ${failures.map(result => errorMessage(result.reason)).join('; ')}. Retry with Refresh.`);
      setUnavailable(inbox.status === 'rejected' && weekly.status === 'rejected' && isUnavailable(inbox.reason) && isUnavailable(weekly.reason));
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const applyDigestRun = useCallback(
    async (run: JobRunStatus, activeMessage?: string) => {
      if (!alive.current) return;
      setDigestPollFailures(0);
      setDigestRun(run);
      if (run.status === 'completed') {
        const created = run.result?.created_count ?? 0;
        const insightId = run.result?.insight_id ?? undefined;
        const message = run.result?.message || 'Digest run completed.';
        if (run.notification_status === 'failed') {
          setDigestNotice({
            kind: 'warning',
            text: 'Weekly digest completed, but notification delivery failed. The saved report is available below; Retry will try delivery again.',
          });
          await refresh(insightId);
          return;
        }
        setDigestNotice({
          kind: created > 0 || insightId ? 'success' : 'warning',
          text:
            created > 0
              ? `Weekly digest completed: ${message}`
                : insightId ? `Weekly report already available: ${message}` : `Weekly digest completed without a new insight: ${message}`,
        });
              await refresh(insightId);
      } else if (run.status === 'failed') {
        setDigestNotice({ kind: 'error', text: describeRunFailure(run) });
      } else {
        const retryAt = run.available_at ? new Date(run.available_at) : null;
        const waitingToRetry =
          run.status === 'queued' &&
          run.attempt > 0 &&
          run.error?.message &&
          retryAt !== null &&
          !Number.isNaN(retryAt.getTime()) &&
          retryAt.getTime() > Date.now();
        setDigestNotice({
          kind: 'info',
          text: waitingToRetry
            ? `Weekly digest is waiting to retry. ${describeRunFailure(run)} Next attempt ${formatRelative(run.available_at ?? undefined)}; status updates automatically.`
            : activeMessage || `Weekly digest ${run.status === 'running' ? 'is generating your report' : 'is queued'}. Status updates automatically.`,
        });
      }
    },
    [refresh],
  );

  useEffect(() => {
    if (
      !digestRun ||
      !['queued', 'running'].includes(digestRun.status) ||
      digestPollFailures >= 5
    ) {
      return undefined;
    }
    let alive = true;
    const delay = Math.min(30_000, 2_000 * 2 ** digestPollFailures);
    const timer = window.setTimeout(() => {
      void jobsApi
        .getStatus(digestRun.run_id)
        .then(async (next) => {
          if (!alive) return;
          await applyDigestRun(next);
        })
        .catch((err) => {
          if (alive) {
            setDigestPollFailures((failures) => {
              const next = failures + 1;
              setDigestNotice({
                kind: next >= 5 ? 'warning' : 'info',
                text:
                  next >= 5
                    ? `Digest status is temporarily unavailable: ${errorMessage(err)}. Select Check status to reconnect.`
                    : `Digest status reconnect ${next} of 5: ${errorMessage(err)}`,
              });
              return next;
            });
          }
        });
    }, delay);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [applyDigestRun, digestPollFailures, digestRun]);

  const loadDispatchedRun = useCallback(
    async (dispatch: JobRunDispatch, acceptedMessage: string) => {
      if (!alive.current) return;
      // The run is durably accepted once dispatch returns; keep its ID even if
      // the first status read fails so polling and Check status can recover.
      const accepted: JobRunStatus = {
        run_id: dispatch.run_id,
        job_name: 'weekly-digest',
        period: '',
        executor: '',
        status: dispatch.status === 'running' ? 'running' : 'queued',
        stage: dispatch.stage,
        attempt: 0,
        max_attempts: 0,
        created_at: '',
        updated_at: '',
        correlation_id: dispatch.correlation_id,
      };
      setDigestRun(accepted);
      setDigestNotice({ kind: 'info', text: acceptedMessage });
      try {
        await applyDigestRun(await jobsApi.getStatus(dispatch.run_id), acceptedMessage);
      } catch (err) {
        if (!alive.current) return;
        setDigestPollFailures(1);
        setDigestNotice({
          kind: 'info',
          text: `${acceptedMessage} Status is reconnecting: ${errorMessage(err)}`,
        });
      }
    },
    [applyDigestRun],
  );

  const runDigest = useCallback(async () => {
    setDigestStarting(true);
    setDigestPollFailures(0);
    setDigestNotice(null);
    try {
      const dispatch = await jobsApi.run('weekly-digest');
      const source = demoMode ? ' using the explicit offline demo executor' : '';
      await loadDispatchedRun(
        dispatch,
        dispatch.deduplicated
          ? `Existing weekly digest run loaded${source}.`
          : `Weekly digest queued${source}. Status updates automatically.`,
      );
    } catch (err) {
      setDigestNotice({
        kind: 'error',
        text: isUnavailable(err)
          ? 'Weekly digest job is not available on this backend.'
          : digestFailure(errorMessage(err)),
      });
    } finally {
      setDigestStarting(false);
    }
  }, [demoMode, loadDispatchedRun]);

  const updateReport = useCallback(async (insightId: string) => {
    if (refreshInFlight.current) return;
    refreshInFlight.current = true;
    setDigestStarting(true);
    setDigestPollFailures(0);
    setDigestNotice(null);
    try {
      const dispatch = await jobsApi.refreshReport(insightId);
      await loadDispatchedRun(
        dispatch,
        dispatch.deduplicated
          ? 'Existing updated report run loaded. Original report preserved.'
          : 'Updated report queued with fresh read-only data. Savings use your signed-in account; weekly notifications are suppressed.',
      );
    } catch (err) {
      setDigestNotice({ kind: 'error', text: `Report update failed: ${errorMessage(err)}` });
    } finally {
      refreshInFlight.current = false;
      setDigestStarting(false);
    }
  }, [loadDispatchedRun]);

  const retryDigest = useCallback(async () => {
    if (
      !digestRun ||
      (digestRun.status !== 'failed' && digestRun.notification_status !== 'failed')
    ) return;
    setDigestStarting(true);
    setDigestPollFailures(0);
    try {
      const dispatch = await jobsApi.retry(digestRun.run_id);
      await loadDispatchedRun(
        dispatch,
        'Weekly digest retry queued. Status updates automatically.',
      );
    } catch (err) {
      setDigestNotice({ kind: 'error', text: `Weekly digest retry failed: ${errorMessage(err)}` });
    } finally {
      setDigestStarting(false);
    }
  }, [digestRun, loadDispatchedRun]);

  const digestActive = digestRun?.status === 'queued' || digestRun?.status === 'running';
  const digestPolling = digestActive && digestPollFailures < 5;
  const digestRunning = digestStarting || digestPolling;

  const checkDigestStatus = useCallback(async () => {
    if (!digestRun) return;
    setDigestStarting(true);
    try {
      const current = await jobsApi.getStatus(digestRun.run_id);
      await applyDigestRun(current);
    } catch (err) {
      setDigestNotice({
        kind: 'warning',
        text: `Digest status is temporarily unavailable: ${errorMessage(err)}.`,
      });
    } finally {
      setDigestStarting(false);
    }
  }, [applyDigestRun, digestRun]);

  const latestWeekly = useMemo(() => savedItems.find((item) => item.job_name === 'weekly-digest'), [savedItems]);

  const askHaris = useCallback(
    (insight: Insight) => {
      const prompt = `Tell me more about this insight and what I should do: "${insight.title}" — ${truncate(
        insight.summary,
        600,
      )}`;
      setChatPrefill(insight.job_name === 'weekly-digest' ? digestDiscussion(insight) : prompt, owner);
      navigate(`/chat?new=${Date.now()}`);
    },
    [navigate, owner],
  );

  const renderActions = useCallback(
    (insight: Insight) => (
      <>
        {insight.job_name === 'weekly-digest' && insight.id === latestWeekly?.id && (
          <UpdatedReportButton
            busy={digestStarting}
            active={digestActive}
            onGenerate={() => void updateReport(insight.id)}
          />
        )}
        <Button icon={<Chat24Regular />} onClick={() => askHaris(insight)}>
          Ask Haris about this
        </Button>
      </>
    ),
    [askHaris, digestActive, digestStarting, latestWeekly, updateReport],
  );

  const currentNoticeKey = digestNotice ? noticeKey(digestNotice, digestRun) : null;

  return (
    <div className="panel-page">
      <div className="panel-header panel-header--inline">
        <div>
          <h1>Insights</h1>
          <p>Your weekly view of Azure spend and opportunities.</p>
        </div>
        <span className="panel-live-chip">
          <span className="panel-live-chip__dot" />
          Proactive scans
        </span>
      </div>

      <div className="panel-card">
        <div className="insights-toolbar">
          <Tooltip
            content={demoMode ? 'Run the weekly digest now (demo — simulated data)' : 'Run the weekly digest now'}
            relationship="description"
          >
            <Button
              appearance="primary"
              icon={digestRunning ? <Spinner size="tiny" /> : <Play24Regular />}
              onClick={() => void (digestActive ? checkDigestStatus() : runDigest())}
              disabled={digestRunning}
            >
              {digestRunning
                ? 'Running digest...'
                : digestActive
                  ? 'Check digest status'
                  : 'Run weekly digest'}
            </Button>
          </Tooltip>
          <Tooltip content="Refresh insights" relationship="label">
            <Button icon={<ArrowClockwise24Regular />} onClick={() => void refresh()} disabled={loading}>
              Refresh
            </Button>
          </Tooltip>
        </div>
      </div>

      {digestNotice && currentNoticeKey !== dismissedNotice && (
        <DigestStatusBar
          notice={digestNotice}
          run={digestRun}
          previousReportShown={digestRun?.status === 'failed' && Boolean(latestWeekly)}
          canRetry={digestRun?.status === 'failed' || digestRun?.notification_status === 'failed'}
          retryDisabled={digestStarting}
          onRetry={() => void retryDigest()}
          onDismiss={() => setDismissedNotice(currentNoticeKey)}
        />
      )}

      {loading && (
        <div className="panel-card panel-empty">
          <Spinner label="Loading insights..." />
        </div>
      )}

      {!loading && unavailable && displayItems.length === 0 && (
        <div className="panel-card panel-empty">Insights aren't enabled on this backend yet.</div>
      )}

      {!loading && error && <div className="panel-error" role="alert">{displayItems.length > 0 && 'Showing saved reports; some data could not be refreshed. '}{error}</div>}

      {!loading && !unavailable && !error && displayItems.length === 0 && !targetId && (
        <div className="panel-card panel-empty">No insights yet — proactive scans will post findings here.</div>
      )}

      {targetError && <div className="panel-error" role="alert">{targetError}</div>}
      {targetId && !exactTarget && !targetError && <Spinner label="Opening saved report..." />}
      {displayItems.length > 0 && (
        <div ref={targetRef}>
          <InsightsList key={`${owner}:${targetId}:${targetVersion}`} items={displayItems} pinnedInsight={exactTarget} renderActions={renderActions} />
        </div>
      )}
    </div>
  );
}
