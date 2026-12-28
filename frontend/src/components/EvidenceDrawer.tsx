// Evidence chip + side drawer: lists every tool call behind an answer with
// its data provenance (source, scope, window, currency, freshness, query hash).

import { useState } from 'react';
import {
  Button,
  DrawerBody,
  DrawerHeader,
  DrawerHeaderTitle,
  OverlayDrawer,
  Tooltip,
} from '@fluentui/react-components';
import { Dismiss24Regular, DocumentSearch16Regular } from '@fluentui/react-icons';
import type { EvidenceItem } from '../utils/evidence';
import './EvidenceDrawer.css';

interface EvidenceDrawerProps {
  evidence?: EvidenceItem[];
}

function formatAsOf(value?: string | null): string {
  if (!value) return '—';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString();
}

function Field({ label, value, mono }: { label: string; value?: string | number | null; mono?: boolean }) {
  const display = value === undefined || value === null || value === '' ? '—' : String(value);
  return (
    <div className="evidence-field">
      <dt>{label}</dt>
      <dd className={mono ? 'evidence-mono' : undefined} title={display}>
        {display}
      </dd>
    </div>
  );
}

export default function EvidenceDrawer({ evidence }: EvidenceDrawerProps) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);

  if (!evidence || evidence.length === 0) return null;

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(text);
      setTimeout(() => setCopied(null), 1500);
    } catch {
      /* clipboard unavailable */
    }
  };

  return (
    <>
      <div className="evidence-chip-row">
        <button
          type="button"
          className="evidence-chip"
          onClick={() => setOpen(true)}
          aria-label={`Show evidence for ${evidence.length} tool call${evidence.length === 1 ? '' : 's'}`}
        >
          <DocumentSearch16Regular aria-hidden />
          Evidence
          <span className="evidence-chip__count">{evidence.length}</span>
        </button>
      </div>

      <OverlayDrawer
        position="end"
        size="medium"
        open={open}
        onOpenChange={(_, data) => setOpen(data.open)}
      >
        <DrawerHeader>
          <DrawerHeaderTitle
            action={
              <Button
                appearance="subtle"
                aria-label="Close evidence"
                icon={<Dismiss24Regular />}
                onClick={() => setOpen(false)}
              />
            }
          >
            Evidence
          </DrawerHeaderTitle>
          <p className="evidence-subtitle">
            Data sources behind this answer. Every figure traces back to one of these tool calls.
          </p>
        </DrawerHeader>
        <DrawerBody>
          <ol className="evidence-list">
            {evidence.map((item, i) => {
              const p = item.provenance;
              return (
                <li key={item.id} className="evidence-item">
                  <div className="evidence-item__head">
                    <span className="evidence-item__index">{i + 1}</span>
                    <code className="evidence-item__tool">{item.tool}</code>
                    <span className="evidence-item__source">{p.source}</span>
                  </div>
                  <dl className="evidence-grid">
                    <Field label="Scope" value={p.scope} mono />
                    <Field label="Window" value={p.window} />
                    <Field label="Cost metric" value={p.cost_metric} />
                    <Field label="Currency" value={p.currency} />
                    <Field label="Rows" value={p.row_count} />
                    <Field label="As of" value={formatAsOf(p.as_of)} />
                  </dl>
                  {p.query_hash && (
                    <div className="evidence-hash">
                      <span>Query hash</span>
                      <Tooltip content={copied === p.query_hash ? 'Copied' : 'Copy query hash'} relationship="label">
                        <button type="button" className="evidence-hash__value" onClick={() => copy(p.query_hash!)}>
                          {p.query_hash}
                        </button>
                      </Tooltip>
                    </div>
                  )}
                </li>
              );
            })}
          </ol>
        </DrawerBody>
      </OverlayDrawer>
    </>
  );
}
