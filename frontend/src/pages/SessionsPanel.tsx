// src/pages/SessionsPanel.tsx
//
// PR #71 — Sessions Panel
// Browse recent conversations + FTS5 search with bookend+window+scroll
// shape. Mirrors Hermes session_search semantics exactly.

import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Button,
  Input,
  Spinner,
  Tab,
  TabList,
} from '@fluentui/react-components';
import {
  ArrowClockwise24Regular,
  ArrowLeft24Regular,
  ArrowRight24Regular,
  Search24Regular,
} from '@fluentui/react-icons';
import {
  sessionsApi,
  type SessionBrowseItem,
  type SessionHit,
  type SessionMessage,
} from '../api/platformApi';
import './Panels.css';
import type { ApiErrorLike } from '../utils/apiError';

type Mode = 'browse' | 'search';

function MessageRow({ msg }: { msg: SessionMessage }) {
  const cls = `session-msg${msg.anchor ? ' session-msg--anchor' : ''}`;
  return (
    <div className={cls}>
      <div className="session-msg__role">
        {msg.role}{msg.anchor ? ' · match' : ''}
      </div>
      <div className="session-msg__content">{msg.content}</div>
    </div>
  );
}

function HitCard({
  hit,
  onOpen,
}: {
  hit: SessionHit;
  onOpen: (sessionId: string, anchor: number) => void;
}) {
  return (
    <div className="panel-list__row">
      <div className="panel-list__row-head">
        <div className="panel-list__row-title">
          {hit.title || hit.session_id.slice(0, 24) + '…'}
        </div>
        <div className="panel-list__row-meta">
          {hit.when} · {hit.source}
        </div>
      </div>
      {hit.snippet && (
        <div className="panel-list__row-body session-snippet">{hit.snippet}</div>
      )}
      {hit.messages && hit.messages.length > 0 && (
        <div className="panel-card" style={{ background: 'var(--colorNeutralBackground2)', gap: 4 }}>
          <div className="panel-stat__label">Context around match</div>
          {hit.messages.slice(0, 6).map((m) => <MessageRow key={m.id} msg={m} />)}
          {hit.match_message_id !== undefined && (
            <div className="panel-list__row-actions">
              <Button
                appearance="primary"
                size="small"
                onClick={() => onOpen(hit.session_id, hit.match_message_id!)}
              >
                Open in scroll view
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ScrollView({
  sessionId,
  anchor,
  onClose,
}: {
  sessionId: string;
  anchor: number;
  onClose: () => void;
}) {
  const [around, setAround] = useState(anchor);
  const [messages, setMessages] = useState<SessionMessage[]>([]);
  const [before, setBefore] = useState(0);
  const [after, setAfter] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (id: number) => {
    setLoading(true);
    setError(null);
    try {
      const r = await sessionsApi.scroll(sessionId, id, 8);
      setMessages(r.messages);
      setBefore(r.messages_before);
      setAfter(r.messages_after);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Scroll failed');
    } finally {
      setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => { void load(around); }, [around, load]);

  return (
    <div className="panel-card">
      <div className="panel-toolbar">
        <Button appearance="subtle" onClick={onClose}>← Back to results</Button>
        <div className="grow" />
        <Button
          icon={<ArrowLeft24Regular />}
          onClick={() => messages.length && setAround(messages[0].id)}
          disabled={loading || before === 0 || messages.length === 0}
        >
          Older
        </Button>
        <Button
          icon={<ArrowRight24Regular />}
          iconPosition="after"
          onClick={() => messages.length && setAround(messages[messages.length - 1].id)}
          disabled={loading || after === 0 || messages.length === 0}
        >
          Newer
        </Button>
      </div>
      <div className="panel-list__row-meta">
        Session <code>{sessionId}</code> · {before} before · {after} after
      </div>
      {error && <div className="panel-error">{error}</div>}
      {loading ? (
        <div className="panel-empty"><Spinner size="small" label="Loading messages…" /></div>
      ) : (
        <div className="panel-list">
          {messages.map((m) => <MessageRow key={m.id} msg={m} />)}
        </div>
      )}
    </div>
  );
}

export default function SessionsPanel() {
  const [mode, setMode] = useState<Mode>('browse');
  const [query, setQuery] = useState('');
  const [browse, setBrowse] = useState<SessionBrowseItem[]>([]);
  const [hits, setHits] = useState<SessionHit[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scrolling, setScrolling] = useState<{ session: string; anchor: number } | null>(null);

  const loadBrowse = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const r = await sessionsApi.browse(20);
      setBrowse(r.sessions);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Browse failed');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (mode === 'browse') void loadBrowse();
  }, [mode, loadBrowse]);

  const runSearch = async () => {
    if (!query.trim()) return;
    setLoading(true);
    setError(null);
    try {
      const r = await sessionsApi.search(query.trim(), 5);
      setHits(r.hits);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Search failed');
    } finally {
      setLoading(false);
    }
  };

  const browseItems = useMemo(() => {
    return browse.map((s) => (
      <div className="panel-list__row" key={s.session_id}>
        <div className="panel-list__row-head">
          <div className="panel-list__row-title">
            {s.title || s.session_id.slice(0, 24) + '…'}
          </div>
          <div className="panel-list__row-meta">
            {s.last_active ? new Date(s.last_active * 1000).toLocaleString() : ''} · {s.message_count ?? '?'} msgs
          </div>
        </div>
        {s.preview && <div className="panel-list__row-body">{s.preview}</div>}
        <div className="panel-list__row-meta">
          <code>{s.session_id}</code> · {s.source}
        </div>
      </div>
    ));
  }, [browse]);

  if (scrolling) {
    return (
      <div className="panel-page">
        <div className="panel-header">
          <h1>Session detail</h1>
          <p>Scroll forward and backward through the conversation around the matched message.</p>
        </div>
        <ScrollView
          sessionId={scrolling.session}
          anchor={scrolling.anchor}
          onClose={() => setScrolling(null)}
        />
      </div>
    );
  }

  return (
    <div className="panel-page">
      <div className="panel-header">
        <h1>Sessions</h1>
        <p>Search your past chats or browse the most recent ones.</p>
      </div>

      <div className="panel-card">
        <TabList
          selectedValue={mode}
          onTabSelect={(_, d) => setMode(d.value as Mode)}
        >
          <Tab value="browse">Recent</Tab>
          <Tab value="search">Search</Tab>
        </TabList>

        {mode === 'search' && (
          <div className="panel-toolbar">
            <Input
              className="grow"
              placeholder='Words or "exact phrases", e.g. budget "savings plan"'
              value={query}
              onChange={(_, d) => setQuery(d.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') runSearch(); }}
              contentBefore={<Search24Regular />}
            />
            <Button appearance="primary" onClick={runSearch} disabled={loading || !query.trim()}>
              Search
            </Button>
          </div>
        )}

        {mode === 'browse' && (
          <div className="panel-toolbar">
            <div className="grow" />
            <Button
              icon={<ArrowClockwise24Regular />}
              appearance="subtle"
              onClick={loadBrowse}
              disabled={loading}
            >
              Refresh
            </Button>
          </div>
        )}

        {error && <div className="panel-error">{error}</div>}

        {loading ? (
          <div className="panel-empty"><Spinner size="small" label="Loading…" /></div>
        ) : mode === 'browse' ? (
          browse.length === 0 ? (
            <div className="panel-empty">No sessions recorded yet.</div>
          ) : (
            <div className="panel-list">{browseItems}</div>
          )
        ) : (
          hits.length === 0 ? (
            <div className="panel-empty">
              {query.trim() ? 'No matches. Try other or fewer words.' : 'Type words or a "quoted phrase" above to search.'}
            </div>
          ) : (
            <div className="panel-list">
              {hits.map((h) => (
                <HitCard
                  key={h.session_id + ':' + (h.match_message_id ?? 0)}
                  hit={h}
                  onOpen={(sid, anchor) => setScrolling({ session: sid, anchor })}
                />
              ))}
            </div>
          )
        )}
      </div>
    </div>
  );
}
