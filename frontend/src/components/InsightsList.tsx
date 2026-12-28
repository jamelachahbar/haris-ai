import { memo, useCallback, useMemo, useState, type ReactNode } from 'react';
import { Button, Input, ToggleButton } from '@fluentui/react-components';
import type { Insight } from '../api/harnessApi';
import WeeklyDigestReport from './WeeklyDigestReport';
import {
  applyInsightFilters,
  DEFAULT_INSIGHT_FILTERS,
  distinctValues,
  hasActiveFilters,
  insightKey,
  insightSearchText,
  reportVersion,
  type InsightFilters,
} from '../utils/insightFilters';
import { formatDate } from '../utils/weeklyDigest';
import './InsightsList.css';
import { CalendarLtr20Regular, DocumentText24Regular } from '@fluentui/react-icons';

function formatShortDate(value?: string): string {
  if (!value) return 'Date unavailable';
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

function severityChipClass(severity: string): string {
  return `insight-chip insight-chip--${severity.toLowerCase()}`;
}

function toggleValue(values: string[], value: string): string[] {
  return values.includes(value) ? values.filter(item => item !== value) : [...values, value];
}

const InsightCard = memo(function InsightCard({
  insight,
  open,
  onToggle,
  renderActions,
}: {
  insight: Insight;
  open: boolean;
  onToggle: (key: string, open: boolean) => void;
  renderActions: (insight: Insight) => ReactNode;
}) {
  const isDigest = insight.job_name === 'weekly-digest';
  const version = reportVersion(insight);
  const key = insightKey(insight);
  return (
    <details
      className="panel-list__row insight-card"
      data-report-type={isDigest ? 'weekly-digest' : undefined}
      open={open}
      onToggle={event => {
        const next = event.currentTarget.open;
        if (next !== open) onToggle(key, next);
      }}
    >
      <summary className="insight-card__summary">
        <span className="insight-card__title">{insight.title}</span>
        <span className="insight-card__badges">
          <span className="insight-chip" title={formatDate(insight.created_at)}>
            {isDigest
              ? `Version ${version}${version > 1 ? ' (updated)' : ''} · ${formatShortDate(insight.created_at)}`
              : formatShortDate(insight.created_at)}
          </span>
          {insight.severity && <span className={severityChipClass(insight.severity)}>{insight.severity}</span>}
          {insight.job_name && <span className="insight-chip">{insight.job_name}</span>}
        </span>
      </summary>
      {isDigest && (
        <header className="insight-report-header">
          <div>
            <span className="insight-report-period"><CalendarLtr20Regular aria-hidden="true" />{insight.title.match(/\d{4}-W\d{2}/)?.[0] ?? 'Weekly report'}</span>
            <h2>Weekly FinOps digest</h2>
            <p>Updated {formatShortDate(insight.created_at)} · Version {version}</p>
          </div>
          <DocumentText24Regular className="insight-report-icon" aria-hidden="true" />
        </header>
      )}
      <div className="panel-list__row-body">
        {isDigest ? (
          <WeeklyDigestReport summary={insight.summary} details={insight.details} generatedAt={insight.created_at} />
        ) : insight.summary || 'No summary provided.'}
      </div>
      {!isDigest && (
        <details className="insight-details">
          <summary>Details</summary>
          <pre>{JSON.stringify(insight.details, null, 2)}</pre>
        </details>
      )}
      <div className="panel-list__row-actions">{renderActions(insight)}</div>
    </details>
  );
});

export default function InsightsList({
  items,
  renderActions,
  initialFilters = DEFAULT_INSIGHT_FILTERS,
  pinnedInsight,
}: {
  items: Insight[];
  renderActions: (insight: Insight) => ReactNode;
  initialFilters?: InsightFilters;
  pinnedInsight?: Insight | null;
}) {
  const [filters, setFilters] = useState<InsightFilters>(initialFilters);
  const [openState, setOpenState] = useState<Record<string, boolean>>({});

  const searchIndex = useMemo(() => new Map(items.map(item => [item, insightSearchText(item)])), [items]);
  const jobOptions = useMemo(() => distinctValues(items, 'job_name'), [items]);
  const severityOptions = useMemo(() => distinctValues(items, 'severity'), [items]);
  const { shown, hiddenOlder, total } = useMemo(
    () => {
      const result = applyInsightFilters(items, filters, item => searchIndex.get(item) ?? '');
      if (!pinnedInsight) return result;
      const pinnedKey = insightKey(pinnedInsight);
      const wasHidden = !result.shown.some(item => insightKey(item) === pinnedKey);
      return {
        ...result,
        shown: [pinnedInsight, ...result.shown.filter(item => insightKey(item) !== pinnedKey)],
        hiddenOlder: Math.max(0, result.hiddenOlder - (wasHidden && filters.latestOnly ? 1 : 0)),
      };
    },
    [filters, items, searchIndex, pinnedInsight],
  );
  const active = hasActiveFilters(filters);
  // One stable text node so the live region only announces actual count changes.
  const countLabel = useMemo(() => `Showing ${shown.length} of ${total}`, [shown.length, total]);

  const onToggle = useCallback((key: string, open: boolean) => {
    setOpenState(state => ({ ...state, [key]: open }));
  }, []);
  const setAllOpen = useCallback((open: boolean) => {
    setOpenState(Object.fromEntries(shown.map(item => [insightKey(item), open])));
  }, [shown]);
  const clearFilters = useCallback(() => setFilters(DEFAULT_INSIGHT_FILTERS), []);

  return (
    <div className="insights-list">
      <div className="panel-card insights-list__controls">
        <Input
          className="insights-filter"
          style={{ width: '100%', maxWidth: '28rem', height: '2.5rem', flex: '0 1 28rem' }}
          value={filters.text}
          onChange={(_, data) => setFilters(state => ({ ...state, text: data.value }))}
          placeholder="Filter by title, summary or report content..."
          aria-label="Filter insights"
        />
        <div className="insights-list__chips">
          {jobOptions.length > 0 && (
            <div className="insights-list__chip-group" role="group" aria-label="Filter by job type">
              <span className="insights-list__chip-label" aria-hidden="true">Job</span>
              {jobOptions.map(job => (
                <ToggleButton
                  key={job}
                  size="small"
                  shape="circular"
                  checked={filters.jobs.includes(job)}
                  onClick={() => setFilters(state => ({ ...state, jobs: toggleValue(state.jobs, job) }))}
                >
                  {job}
                </ToggleButton>
              ))}
            </div>
          )}
          {severityOptions.length > 0 && (
            <div className="insights-list__chip-group" role="group" aria-label="Filter by severity">
              <span className="insights-list__chip-label" aria-hidden="true">Severity</span>
              {severityOptions.map(severity => (
                <ToggleButton
                  key={severity}
                  size="small"
                  shape="circular"
                  checked={filters.severities.includes(severity)}
                  onClick={() => setFilters(state => ({ ...state, severities: toggleValue(state.severities, severity) }))}
                >
                  {severity}
                </ToggleButton>
              ))}
            </div>
          )}
          <ToggleButton
            size="small"
            shape="circular"
            checked={filters.latestOnly}
            onClick={() => setFilters(state => ({ ...state, latestOnly: !state.latestOnly }))}
          >
            Latest only
          </ToggleButton>
        </div>
        <div className="insights-list__summary">
          <p className="insights-list__count" aria-live="polite" aria-atomic="true">{countLabel}</p>
          {filters.latestOnly && hiddenOlder > 0 && (
            <p className="insights-list__hint">
              {hiddenOlder} older version{hiddenOlder === 1 ? '' : 's'} hidden.
              <Button
                appearance="transparent"
                size="small"
                onClick={() => setFilters(state => ({ ...state, latestOnly: false }))}
              >
                Show all versions
              </Button>
            </p>
          )}
          <div className="insights-list__actions">
            {active && (
              <Button size="small" onClick={clearFilters}>
                Clear filters
              </Button>
            )}
            <Button size="small" appearance="subtle" onClick={() => setAllOpen(true)} disabled={shown.length === 0}>
              Expand all
            </Button>
            <Button size="small" appearance="subtle" onClick={() => setAllOpen(false)} disabled={shown.length === 0}>
              Collapse all
            </Button>
          </div>
        </div>
      </div>

      {shown.length === 0 ? (
        <div className="panel-card panel-empty insights-list__empty">
          <p>No insights match these filters.</p>
          {active && <Button onClick={clearFilters}>Clear filters</Button>}
        </div>
      ) : (
        <div className="panel-list">
          {shown.map((insight, index) => {
            const key = insightKey(insight);
            return (
              <InsightCard
                key={key}
                insight={insight}
                open={openState[key] ?? index === 0}
                onToggle={onToggle}
                renderActions={renderActions}
              />
            );
          })}
        </div>
      )}
    </div>
  );
}
