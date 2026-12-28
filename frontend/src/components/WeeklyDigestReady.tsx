import { useEffect, useState } from 'react';
import { Button } from '@fluentui/react-components';
import { Chat24Regular, Document24Regular } from '@fluentui/react-icons';
import { useNavigate } from 'react-router-dom';
import { insightsApi, type Insight, type InsightChatPrefill } from '../api/harnessApi';
import { digestDiscussion, reportVersion } from '../utils/insightFilters';
import { weeklyDigestSummary } from '../utils/weeklyDigest';
import { useFeatures } from '../contexts/FeatureContext';
import './WeeklyDigestReady.css';

export default function WeeklyDigestReady({ owner, onDiscuss }: {
  owner: string | null;
  onDiscuss: (prefill: InsightChatPrefill) => void;
}) {
  const navigate = useNavigate();
  const { features } = useFeatures();
  const enabled = features.weekly_insights;
  const [loaded, setLoaded] = useState<{ owner: string; digest: Insight; seen: boolean } | null>(null);
  useEffect(() => {
    setLoaded(null);
    if (!owner || !enabled) return;
    const controller = new AbortController();
    let alive = true;
    void insightsApi.latestWeeklyDigest(controller.signal).then(digest => {
      if (!alive || !digest) return;
      let seen = false;
      try { seen = localStorage.getItem(`haris.digest.seen.${encodeURIComponent(owner)}`) === `${digest.id}:${reportVersion(digest)}`; } catch { /* Storage is optional. */ }
      setLoaded({ owner, digest, seen });
    }).catch(() => { if (alive) setLoaded(null); });
    return () => { alive = false; controller.abort(); };
  }, [owner, enabled]);
  if (!enabled || !loaded || loaded.owner !== owner) return null;
  const { digest, seen } = loaded;
  const version = reportVersion(digest);
  const summary = weeklyDigestSummary(digest.details);
  const markSeen = () => {
    try { localStorage.setItem(`haris.digest.seen.${encodeURIComponent(loaded.owner)}`, `${digest.id}:${version}`); } catch { /* Storage is optional. */ }
    setLoaded({ ...loaded, seen: true });
  };
  return (
    <section className="weekly-digest-ready" aria-label="Saved weekly digest">
      <div className="weekly-digest-ready__icon"><Document24Regular aria-hidden="true" /></div>
      <div className="weekly-digest-ready__text">
        <strong>{seen ? 'Weekly digest' : 'Weekly digest ready'}</strong>
        <span>{String(digest.details.report_period ?? digest.details.period ?? 'Saved report')} · Version {version}</span>
      </div>
      <div className={`weekly-digest-ready__summary weekly-digest-ready__summary--${summary.direction}`}>
        <strong>{summary.amount}</strong>
        <span>{summary.change}</span>
      </div>
      <div className="weekly-digest-ready__actions">
        <Button size="small" icon={<Document24Regular />} onClick={() => {
          markSeen();
          navigate(`/insights?insightId=${encodeURIComponent(digest.id)}&reportVersion=${version}`);
        }}>View</Button>
        <Button size="small" appearance="primary" icon={<Chat24Regular />} onClick={() => {
          markSeen();
          onDiscuss(digestDiscussion(digest));
        }}>Discuss</Button>
      </div>
    </section>
  );
}