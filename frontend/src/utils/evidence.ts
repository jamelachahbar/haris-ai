// Extracts tool-call provenance ("evidence") from SSE events.
//
// The backend attaches a `provenance` block to FinOps tool results
// ({source, scope, window, currency, as_of, query_hash, row_count, cost_metric}).
// It can arrive either as a top-level `provenance` field on any SSE event, or
// inside a `tool_result` event whose `content` is the tool's JSON output.

import { isProvenance, type Provenance } from '../api/harnessApi';

export interface EvidenceItem {
  id: string;
  tool: string;
  provenance: Provenance;
  timestamp: number;
}

const TOOL_RESULT_MARKERS = new Set(['tool_result', 'tool_output', 'provenance', 'evidence']);

type Dict = Record<string, unknown>;

function toolNameOf(...sources: Dict[]): string {
  for (const s of sources) {
    for (const key of ['tool_name', 'tool', 'name', 'function_name', 'toolName']) {
      const v = s[key];
      if (typeof v === 'string' && v) return v;
    }
  }
  return 'tool';
}

function evidenceKey(tool: string, p: Provenance): string {
  return `${tool}|${p.source}|${p.query_hash ?? ''}|${p.as_of ?? ''}|${p.scope ?? ''}|${p.window ?? ''}`;
}

function makeItem(tool: string, p: Provenance): EvidenceItem {
  return { id: evidenceKey(tool, p), tool, provenance: p, timestamp: Date.now() };
}

/** True if the event is a tool-result envelope that must not render as chat text. */
export function isToolResultEvent(data: Dict): boolean {
  return [data.role, data.event, data.type].some(
    (v) => typeof v === 'string' && TOOL_RESULT_MARKERS.has(v),
  );
}

export function extractEvidence(data: Dict): EvidenceItem[] {
  const items: EvidenceItem[] = [];

  const collect = (p: unknown, tool: string) => {
    if (Array.isArray(p)) p.forEach((x) => collect(x, tool));
    else if (isProvenance(p)) items.push(makeItem(tool, p));
  };

  if (data.provenance) collect(data.provenance, toolNameOf(data));

  if (isToolResultEvent(data)) {
    let payload: unknown = data.result ?? data.output ?? data.content;
    if (typeof payload === 'string') {
      try {
        payload = JSON.parse(payload);
      } catch {
        payload = null;
      }
    }
    if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
      const p = payload as Dict;
      collect(p.provenance, toolNameOf(data, p));
    }
  }

  return items;
}

export function mergeEvidence(existing: EvidenceItem[] | undefined, incoming: EvidenceItem[]): EvidenceItem[] {
  const out = [...(existing || [])];
  const seen = new Set(out.map((e) => e.id));
  for (const e of incoming) {
    if (!seen.has(e.id)) {
      seen.add(e.id);
      out.push(e);
    }
  }
  return out;
}
