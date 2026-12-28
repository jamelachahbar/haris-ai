// src/pages/MemoryPanel.tsx
//
// PR #70 — Memory Panel
// Lists the agent's persistent notes (user + agent scopes), lets you add,
// edit, delete, and reset. Mirrors the verbs the agent itself uses, so a
// manual UI edit behaves identically to the agent calling its `memory` tool.

import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Button,
  Spinner,
  Tab,
  TabList,
  Textarea,
  Tooltip,
} from '@fluentui/react-components';
import {
  Add24Regular,
  ArrowClockwise24Regular,
  Delete24Regular,
  Edit24Regular,
  Save24Regular,
  Dismiss24Regular,
} from '@fluentui/react-icons';
import {
  memoryApi,
  type MemoryEntry,
  type MemoryScope,
  type MemoryStats,
} from '../api/platformApi';
import './Panels.css';
import type { ApiErrorLike } from '../utils/apiError';

const SCOPES: { id: MemoryScope; label: string; hint: string }[] = [
  {
    id: 'user',
    label: 'User notes',
    hint: 'Facts about you that the agent should remember across sessions.',
  },
  {
    id: 'agent',
    label: 'Agent notes',
    hint: 'Facts the agent has recorded itself — workflows, conventions, environment quirks. The agent manages these; you can review or prune them.',
  },
];

interface RowProps {
  entry: MemoryEntry;
  onEdit: (oldText: string, newContent: string) => Promise<void>;
  onDelete: (oldText: string) => Promise<void>;
  busy: boolean;
}

function MemoryRow({ entry, onEdit, onDelete, busy }: RowProps) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(entry.content);

  const idHint = entry.content.slice(0, 40).replace(/\s+/g, ' ');

  return (
    <div className="panel-list__row">
      <div className="panel-list__row-head">
        <div className="panel-list__row-meta">
          {entry.updated_at ? `Updated ${new Date(entry.updated_at).toLocaleString()}` : ''}
          {!entry.updated_at && entry.created_at
            ? `Created ${new Date(entry.created_at).toLocaleString()}`
            : ''}
        </div>
        <div className="panel-list__row-actions">
          {!editing && (
            <Tooltip content="Edit" relationship="label">
              <Button
                appearance="subtle"
                icon={<Edit24Regular />}
                onClick={() => setEditing(true)}
                disabled={busy}
              />
            </Tooltip>
          )}
          {!editing && (
            <Tooltip content="Delete" relationship="label">
              <Button
                appearance="subtle"
                icon={<Delete24Regular />}
                onClick={() => onDelete(idHint)}
                disabled={busy}
              />
            </Tooltip>
          )}
          {editing && (
            <Tooltip content="Save" relationship="label">
              <Button
                appearance="primary"
                icon={<Save24Regular />}
                onClick={async () => {
                  await onEdit(idHint, draft);
                  setEditing(false);
                }}
                disabled={busy || draft.trim() === entry.content.trim()}
              />
            </Tooltip>
          )}
          {editing && (
            <Tooltip content="Cancel" relationship="label">
              <Button
                appearance="subtle"
                icon={<Dismiss24Regular />}
                onClick={() => {
                  setDraft(entry.content);
                  setEditing(false);
                }}
                disabled={busy}
              />
            </Tooltip>
          )}
        </div>
      </div>
      {editing ? (
        <Textarea
          value={draft}
          onChange={(_, d) => setDraft(d.value)}
          rows={Math.min(10, Math.max(3, draft.split('\n').length + 1))}
          resize="vertical"
        />
      ) : (
        <div className="panel-list__row-body">{entry.content}</div>
      )}
    </div>
  );
}

export default function MemoryPanel() {
  const [scope, setScope] = useState<MemoryScope>('user');
  const [entries, setEntries] = useState<MemoryEntry[]>([]);
  const [stats, setStats] = useState<MemoryStats | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState('');

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [list, s] = await Promise.all([memoryApi.list(scope), memoryApi.stats()]);
      setEntries(list.entries);
      setStats(s);
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Failed to load memory');
    } finally {
      setLoading(false);
    }
  }, [scope]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const handleAdd = async () => {
    if (!draft.trim()) return;
    setBusy(true);
    try {
      await memoryApi.add(scope, draft.trim());
      setDraft('');
      setAdding(false);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Add failed');
    } finally {
      setBusy(false);
    }
  };

  const handleEdit = async (oldText: string, newContent: string) => {
    setBusy(true);
    try {
      await memoryApi.replace(scope, oldText, newContent.trim());
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Edit failed');
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (oldText: string) => {
    if (!window.confirm('Delete this entry? This cannot be undone.')) return;
    setBusy(true);
    try {
      await memoryApi.remove(scope, oldText);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Delete failed');
    } finally {
      setBusy(false);
    }
  };

  const handleReset = async () => {
    if (!window.confirm(`Wipe ALL ${scope} memory? This cannot be undone.`)) return;
    if (!window.confirm('Really? This is destructive.')) return;
    setBusy(true);
    try {
      await memoryApi.reset(scope);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Reset failed');
    } finally {
      setBusy(false);
    }
  };

  const activeHint = useMemo(() => SCOPES.find((s) => s.id === scope)?.hint, [scope]);

  // Agent notes are written by the agent itself — the user can review and
  // prune them, but not add new ones. Only user notes are manually addable.
  const canAdd = scope === 'user';

  return (
    <div className="panel-page">
      <div className="panel-header">
        <h1>Memory</h1>
        <p>Persistent notes injected into the agent's system prompt on every turn.</p>
      </div>

        {stats && (
          <div className="panel-grid">
            {SCOPES.map((s) => {
              const st = stats[s.id];
              const chars = st?.total_chars ?? 0;
              return (
                <div className="panel-stat" key={s.id}>
                  <div className="panel-stat__label">{s.label}</div>
                  <div className="panel-stat__value">
                    {st?.count ?? 0} <span style={{ fontSize: 12, fontWeight: 400, color: 'var(--colorNeutralForeground3)' }}>
                      entries · {(chars / 1024).toFixed(1)} KB
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        )}

      <div className="panel-card">
        <TabList
          selectedValue={scope}
          onTabSelect={(_, d) => {
            setScope(d.value as MemoryScope);
            setAdding(false);
          }}
        >
          {SCOPES.map((s) => (
            <Tab key={s.id} value={s.id}>{s.label}</Tab>
          ))}
        </TabList>

        <p style={{ margin: 0, fontSize: 12, color: 'var(--colorNeutralForeground3)' }}>
          {activeHint}
        </p>

        <div className="panel-toolbar">
          {canAdd && (
            <Button
              appearance="primary"
              icon={<Add24Regular />}
              onClick={() => setAdding((v) => !v)}
              disabled={busy}
            >
              {adding ? 'Cancel' : 'Add entry'}
            </Button>
          )}
          <Button
            appearance="subtle"
            icon={<ArrowClockwise24Regular />}
            onClick={reload}
            disabled={loading || busy}
          >
            Refresh
          </Button>
          <div className="grow" />
          <Button
            appearance="subtle"
            icon={<Delete24Regular />}
            onClick={handleReset}
            disabled={busy || entries.length === 0}
          >
            Reset scope
          </Button>
        </div>

        {adding && canAdd && (
          <div className="panel-card" style={{ background: 'var(--colorNeutralBackground2)' }}>
            <Textarea
              placeholder={`New ${scope} note…`}
              value={draft}
              onChange={(_, d) => setDraft(d.value)}
              rows={4}
              resize="vertical"
            />
            <div className="panel-list__row-actions">
              <Button onClick={() => { setDraft(''); setAdding(false); }} disabled={busy}>
                Cancel
              </Button>
              <Button appearance="primary" onClick={handleAdd} disabled={busy || !draft.trim()}>
                Save
              </Button>
            </div>
          </div>
        )}

        {error && <div className="panel-error">{error}</div>}

        {loading ? (
          <div className="panel-empty"><Spinner size="small" label="Loading memory…" /></div>
        ) : entries.length === 0 ? (
          <div className="panel-empty">
            <div>No {scope} entries yet.</div>
            <div style={{ fontSize: 12 }}>
              {canAdd
                ? 'Add one above to give the agent durable context about you.'
                : 'The agent records these itself as it works — nothing to add manually.'}
            </div>
          </div>
        ) : (
          <div className="panel-list">
            {entries.map((e, i) => (
              <MemoryRow
                key={i}
                entry={e}
                onEdit={handleEdit}
                onDelete={handleDelete}
                busy={busy}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
