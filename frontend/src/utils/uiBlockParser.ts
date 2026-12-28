/**
 * UI Block Parser - Extracts structured UI blocks from agent responses
 * 
 * Separated from GenerativeUI component for Vite fast-refresh compatibility.
 * Includes pipe-table detection following the AG-UI generative UI pattern:
 * convert unstructured LLM output into structured UI blocks rendered as
 * rich components rather than markdown.
 */

export interface UIBlock {
  type: 'progress' | 'data-card' | 'metric' | 'alert' | 'steps' | 'comparison' | 'table' | 'kpi-strip' | 'cost-trend' | 'pending';
  data: Record<string, unknown>;
}

export interface TableBlockData {
  columns: string[];
  rows: string[][];
}

/** A content segment — either markdown text or a structured UI block. */
export type ContentSegment =
  | { kind: 'text'; text: string }
  | { kind: 'block'; block: UIBlock };

/**
 * Matches an unterminated `<!--ui:NAME-->` opener (no closing `<!--/ui-->`
 * later in the buffer) and everything after it up to the end of the string.
 *
 * While the agent is streaming a UI block, the opener and the in-progress
 * JSON payload arrive before the closing marker. Without this we'd render
 * the raw `<!--ui:kpi-strip-->{"title":…` text in the chat bubble for the
 * brief window before the closer streams in. We strip the partial tail and
 * surface a `pending` block in its place — once the closer arrives the
 * regular extraction below matches it and replaces the skeleton with the
 * real widget on the next render tick.
 */
const PARTIAL_UI_OPENER = /<!--ui:(\w[\w-]*)-->(?:(?!<!--\/ui-->)[\s\S])*$/;

function extractPartialUIOpener(text: string): { text: string; pendingType: string | null } {
  const match = PARTIAL_UI_OPENER.exec(text);
  if (!match) return { text, pendingType: null };
  return {
    text: text.slice(0, match.index),
    pendingType: match[1] ?? null,
  };
}

/**
 * Parse the JSON payload of a UI block, tolerating the non-standard literals
 * that Python/pandas-backed tools (e.g. the cost-KPI analyzers) emit. Plain
 * `JSON.parse` throws on `NaN`, `Infinity`, `-Infinity`, and the Python
 * `None`/`True`/`False` literals, so a single non-computable KPI value would
 * otherwise fail the whole block. We retry with those tokens normalised to
 * valid JSON before giving up.
 */
function parseBlockJson(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    const sanitized = raw
      .replace(/\bNaN\b/g, 'null')
      .replace(/-Infinity\b/g, 'null')
      .replace(/\bInfinity\b/g, 'null')
      .replace(/\bNone\b/g, 'null')
      .replace(/\bTrue\b/g, 'true')
      .replace(/\bFalse\b/g, 'false');
    return JSON.parse(sanitized);
  }
}

/**
 * Parse content for embedded UI blocks using <!--ui:TYPE-->JSON<!--/ui--> syntax.
 * Returns the remaining text and extracted blocks.
 */
export function parseUIBlocks(content: string): { text: string; blocks: UIBlock[] } {
  const blocks: UIBlock[] = [];
  const blockPattern = /<!--ui:(\w[\w-]*)-->([\s\S]*?)<!--\/ui-->/g;
  let match;
  let text = content;

  while ((match = blockPattern.exec(content)) !== null) {
    const type = match[1] as UIBlock['type'];
    try {
      const data = parseBlockJson(match[2].trim()) as Record<string, unknown>;
      blocks.push({ type, data });
      text = text.replace(match[0], '');
    } catch {
      // If JSON parsing fails, skip this block
      console.warn('Failed to parse UI block:', match[1]);
    }
  }

  // Detect a still-streaming opener and replace it with a skeleton placeholder.
  const partial = extractPartialUIOpener(text);
  if (partial.pendingType) {
    text = partial.text;
    blocks.push({
      type: 'pending',
      data: { pendingType: partial.pendingType },
    });
  }

  return { text: text.trim(), blocks };
}

/* ── Pipe-table detection & extraction ──────────────────── */

/** Check whether a line is a GFM separator row like | --- | --- | */
function isSeparatorRow(text: string): boolean {
  const trimmed = text.trim();
  return /^\|?[\s:?-]+(\|[\s:?-]+)*\|?\s*$/.test(trimmed);
}

/** Check whether a line looks like a pipe-delimited data row. */
function isPipeDataRow(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed) return false;
  const pipes = (trimmed.match(/\|/g) || []).length;
  if (pipes < 1) return false;
  // Reject GFM separator rows
  if (isSeparatorRow(trimmed)) return false;
  return true;
}

/** Parse cells from a pipe-delimited line. */
function parsePipeCells(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  return trimmed.split('|').map(c => {
    let cell = c.trim();
    // Strip matched bold markers (**text**) down to the text for clean data.
    // The UI layer can re-apply formatting if needed.
    cell = cell.replace(/\*\*(.+?)\*\*/g, '$1');
    return cell;
  });
}

function normalizeRowWidth(cells: string[], width: number): string[] {
  if (cells.length === width) return cells;
  if (cells.length > width) return cells.slice(0, width);
  return [...cells, ...Array(width - cells.length).fill('')];
}

/**
 * Build one or more logical tables from a contiguous pipe-row region.
 * Preferred split signal is structural: repeated `header row + separator row`
 * patterns (GFM). If none exists, fallback to a single loose table.
 */
function buildTablesFromPipeLines(pipeLines: string[]): TableBlockData[] {
  if (pipeLines.length < 2) return [];

  const rows = pipeLines
    .map((line) => ({ line, isSeparator: isSeparatorRow(line), cells: parsePipeCells(line) }))
    .filter((row) => row.cells.length >= 2 || row.isSeparator);

  if (rows.length < 2) return [];

  const starts: number[] = [];
  for (let i = 1; i < rows.length; i++) {
    if (!rows[i].isSeparator) continue;
    if (rows[i - 1].isSeparator) continue;
    if (rows[i - 1].cells.length >= 2) {
      starts.push(i - 1);
    }
  }

  // GFM-style multi-table split: [header, sep, ...rows, header, sep, ...rows]
  if (starts.length > 0) {
    const tables: TableBlockData[] = [];
    for (let s = 0; s < starts.length; s++) {
      const start = starts[s];
      const end = s + 1 < starts.length ? starts[s + 1] : rows.length;
      const header = rows[start];
      const separator = rows[start + 1];
      if (!header || !separator || !separator.isSeparator) continue;

      const width = header.cells.length;
      const body = rows
        .slice(start + 2, end)
        .filter((row) => !row.isSeparator)
        .map((row) => normalizeRowWidth(row.cells, width));

      tables.push({
        columns: normalizeRowWidth(header.cells, width),
        rows: body,
      });
    }
    if (tables.length > 0) return tables;
  }

  // Loose fallback for non-GFM output with no delimiter row.
  const dataRows = rows.filter((row) => !row.isSeparator);
  if (dataRows.length < 2) return [];

  const width = dataRows[0].cells.length;
  return [{
    columns: normalizeRowWidth(dataRows[0].cells, width),
    rows: dataRows.slice(1).map((row) => normalizeRowWidth(row.cells, width)),
  }];
}

/**
 * Parse raw agent text into an ordered list of content segments.
 * Tables and <!--ui:TYPE--> blocks appear inline at their original position
 * rather than being appended at the end.
 */
export function extractContentSegments(content: string): ContentSegment[] {
  const segments: ContentSegment[] = [];
  const lines = content.split('\n');
  let textBuffer: string[] = [];

  /** Flush accumulated text lines as a text segment. */
  function flushText() {
    const text = textBuffer.join('\n').trim();
    if (text) {
      // Also extract <!--ui:TYPE-->JSON<!--/ui--> blocks from the text chunk
      const parsed = parseUIBlocks(text);
      if (parsed.text.trim()) {
        segments.push({ kind: 'text', text: parsed.text.trim() });
      }
      for (const block of parsed.blocks) {
        segments.push({ kind: 'block', block });
      }
    }
    textBuffer = [];
  }

  let inCodeFence = false;
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    // Track code fences — never treat lines inside ``` blocks as table rows
    if (line.trimStart().startsWith('```')) {
      inCodeFence = !inCodeFence;
    }

    if (!inCodeFence && isPipeDataRow(line)) {
      // Collect consecutive pipe rows, allowing single blank lines between them
      const pipeLines: string[] = [line];
      let j = i + 1;
      while (j < lines.length) {
        if (lines[j].trimStart().startsWith('```')) break; // stop at code fence
        if (isPipeDataRow(lines[j])) {
          pipeLines.push(lines[j]);
          j++;
        } else if (isSeparatorRow(lines[j])) {
          // Keep separator rows so the dataStart logic can detect them
          pipeLines.push(lines[j]);
          j++;
        } else if (
          lines[j].trim() === '' &&
          j + 1 < lines.length &&
          (isPipeDataRow(lines[j + 1]) || isSeparatorRow(lines[j + 1]))
        ) {
          // Skip single blank line between pipe rows
          j++;
        } else {
          break;
        }
      }

      if (pipeLines.length >= 2) {
        const extracted = buildTablesFromPipeLines(pipeLines);
        if (extracted.length > 0) {
          // Flush any preceding text
          flushText();

          for (const table of extracted) {
            segments.push({
              kind: 'block',
              block: {
                type: 'table',
                data: table as unknown as Record<string, unknown>,
              },
            });
          }

          i = j;
          continue;
        }
      }
    }

    textBuffer.push(line);
    i++;
  }

  // Flush remaining text
  flushText();

  return segments;
}
