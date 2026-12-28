/**
 * remarkAutoCode — a remark plugin that detects unfenced code in paragraph
 * nodes and converts them to proper `code` AST nodes so they render as
 * highlighted code blocks.
 *
 * Works at the AST level (not string preprocessing) for reliability.
 * This is the approach used by Jan (jan-ai) and similar chat UIs.
 */
import type { Root, Paragraph, Code, PhrasingContent } from 'mdast';
import { visit } from 'unist-util-visit';

/* ── Language detection patterns ──────────────────── */

// CLI tools
const CLI_RE = /^(az|aws|gcloud|kubectl|docker|terraform|helm|npm|pip|pip3|cargo|git|curl|wget|ssh|scp|rsync|oc|dotnet|mvn|gradle|brew|apt-get|apt|yum|dnf|choco|winget)\s/i;

// PowerShell cmdlets: Verb-Noun
const PS_CMDLET_RE = /^(Get|Set|New|Remove|Start|Stop|Restart|Invoke|Select|Where|ForEach|Add|Clear|Copy|Export|Import|Move|Out|Read|Write|Test|Update|Enable|Disable|Register|Unregister|Install|Uninstall|Connect|Disconnect)-[A-Z][a-zA-Z]+/;

// Python — broad patterns covering assignment, method calls, imports, etc.
const PYTHON_PATTERNS: RegExp[] = [
  /^import\s+[a-z_]\w*/,                               // import pandas
  /^from\s+[a-z_][\w.]*\s+import\s/,                   // from x import y
  /^def\s+[a-z_]\w*\s*\(/,                             // def func(
  /^class\s+[A-Z]\w*[\s:(]/,                           // class Foo:
  /^[a-z_]\w*\s*=\s*[a-z_]\w*\.\w+\s*\(/,             // data = pd.read_csv(
  /^[a-z_]\w*\s*=\s*[a-z_]\w*\.\w+(\.\w+)*\s*\(/,     // cost = data.groupby(...).sum(
  /^[a-z_]\w*\s*=\s*[a-z_]\w*\[/,                      // anomalies = daily[daily > threshold]
  /^[a-z_]\w*\s*=\s*[a-z_]\w*\.\w+\(\)\s*[*+\-/]/,    // threshold = daily.mean() * 1.5
  /^[a-z_]\w*\s*=\s*["'[{(]/,                         // var = "string" / [list] / {dict} / (tuple)
  /^[a-z_]\w*\.\w+\s*\(/,                              // obj.method(
  /^print\s*\(/,                                        // print(
  /^(requests|urllib|http)\.\w+\s*\(/,                  // requests.get(
  /^(pd|np|plt|sns|tf|torch)\.\w+/,                    // pd.read_csv / np.array / plt.show
  /^(response|result|output|url|params|headers|config|options|payload|body)\s*=\s/,  // common variable assignments
  /^(if|elif|else|for|while|with|try|except|finally|return|yield|raise|assert|pass|break|continue)\s/,  // Python keywords
  /^@\w+/,                                              // decorators
];

// SQL statements
const SQL_RE = /^(SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|CREATE\s+(TABLE|INDEX|VIEW|DATABASE)|ALTER\s+TABLE|DROP\s+(TABLE|INDEX|VIEW|DATABASE)|TRUNCATE|MERGE|WITH)\s/i;

// SQL continuation clauses (for multi-line SQL)
const SQL_CLAUSE_RE = /^(FROM|WHERE|AND|OR|JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|INNER\s+JOIN|OUTER\s+JOIN|CROSS\s+JOIN|ON|GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|OFFSET|UNION|INTERSECT|EXCEPT|SET|VALUES|INTO|AS|BETWEEN|IN\s*\(|NOT\s+IN|LIKE|EXISTS|CASE|WHEN|THEN|ELSE|END|DESC|ASC)\s/i;

// Shell patterns
const SHELL_RE = /^(\$\s[A-Za-z]|export\s+[A-Z_]+=|source\s+|chmod\s+|mkdir\s+[-p]|cp\s+|mv\s+|rm\s+|cat\s+|echo\s+["']|sudo\s+)/;

// Generic code signals (used as tie-breakers / continuation signals)
const CODE_SIGNAL_RE = /^[a-z_]\w*\s*=\s*\S/;          // simple assignment

interface LangMatch { lang: string }

function detectLang(line: string): LangMatch | null {
  const t = line.trim();
  if (!t) return null;

  // Reject obvious prose / markdown
  if (/^#{1,6}\s/.test(t)) return null;
  if (/^>\s/.test(t)) return null;
  if (/^[-*+]\s[A-Z]/.test(t)) return null;
  if (/^\d+\.\s[A-Z]/.test(t)) return null;
  if (/^\|/.test(t)) return null;
  // Reject lines that look like natural language sentences
  // (capital letter start + ends with period, question mark, exclamation, colon)
  if (/^[A-Z][a-z].*[.?!:]\s*$/.test(t) && !/[=()[\]{};]/.test(t)) return null;

  if (CLI_RE.test(t)) return { lang: 'bash' };
  if (PS_CMDLET_RE.test(t)) return { lang: 'powershell' };
  if (SQL_RE.test(t)) return { lang: 'sql' };
  for (const re of PYTHON_PATTERNS) {
    if (re.test(t)) return { lang: 'python' };
  }
  if (SHELL_RE.test(t)) return { lang: 'bash' };

  return null;
}

/** Check if a line is a plausible continuation of a code block. */
function isContinuation(line: string, currentLang: string): boolean {
  const t = line.trim();
  if (!t) return false;

  // Flag/option lines: --name, -n
  if (/^-{1,2}[a-zA-Z]/.test(t)) return true;

  // Pipe continuation (PowerShell / Unix)
  if (t.startsWith('|') && currentLang !== 'sql') return true;

  // Backslash continuation
  if (t.endsWith('\\')) return true;

  // SQL clause continuation
  if (currentLang === 'sql' && SQL_CLAUSE_RE.test(t)) return true;

  // Python-style: lines with assignment, method calls, brackets, semicolons
  if (currentLang === 'python') {
    if (CODE_SIGNAL_RE.test(t)) return true;
    if (/^[a-z_]\w*\.\w+/.test(t)) return true;             // method chain
    if (/^[a-z_]\w*\[/.test(t)) return true;                 // subscript
    if (/^(if|elif|else|for|while|return|print)\s/.test(t)) return true;
    // Line contains balanced parens/brackets suggesting code
    if (/[([{].*[)\]}]/.test(t) && !/^[A-Z][a-z]/.test(t)) return true;
  }

  // Generic: line ends with ), ], ;, {, } — likely code
  if (/[)\]};{]\s*$/.test(t) && !/^[A-Z][a-z]/.test(t)) return true;

  // Indented continuation (4+ spaces or tab) but not in prose context
  if (/^\s{4,}/.test(line) || line.startsWith('\t')) return true;

  return false;
}

/**
 * Extract plain text from a paragraph node's children.
 */
function paragraphText(node: Paragraph): string {
  return node.children
    .map((child: PhrasingContent) => {
      if (child.type === 'text') return child.value;
      if (child.type === 'inlineCode') return child.value;
      if ('children' in child) {
        return (child.children as PhrasingContent[])
          .map((c: PhrasingContent) => ('value' in c ? (c as { value: string }).value : ''))
          .join('');
      }
      return '';
    })
    .join('');
}

/**
 * Remark plugin: detect unfenced code in paragraph nodes and promote
 * them to fenced code blocks. Adjacent code paragraphs are merged into
 * a single code block.
 */
export function remarkAutoCode() {
  return (tree: Root) => {
    // We'll collect indices to replace in a second pass to avoid mutation during visit
    const replacements: Array<{
      parentChildren: Root['children'];
      startIdx: number;
      count: number;
      codeNode: Code;
    }> = [];

    visit(tree, 'root', (root: Root) => {
      const children = root.children;
      let i = 0;

      while (i < children.length) {
        const child = children[i];

        // Only inspect top-level paragraphs
        if (child.type !== 'paragraph') {
          i++;
          continue;
        }

        const text = paragraphText(child as Paragraph);
        const lines = text.split('\n');
        const firstCodeLine = lines.find(l => l.trim() && detectLang(l.trim()));
        if (!firstCodeLine) {
          i++;
          continue;
        }

        const lang = detectLang(firstCodeLine.trim())!.lang;

        // This paragraph contains code. Now greedily absorb consecutive
        // paragraphs that are also code or continuation.
        const codeLines: string[] = [];
        let j = i;

        while (j < children.length) {
          const node = children[j];

          if (node.type === 'paragraph') {
            const pText = paragraphText(node as Paragraph);
            const pLines = pText.split('\n');

            // Check: is every non-empty line either detected code or a continuation?
            const allCode = pLines.every(l => {
              const t = l.trim();
              if (!t) return true; // blank lines are okay
              return detectLang(t) !== null || isContinuation(l, lang);
            });

            if (allCode && pLines.some(l => l.trim())) {
              codeLines.push(...pLines);
              j++;
            } else {
              break;
            }
          } else {
            break;
          }
        }

        if (codeLines.length > 0) {
          const codeNode: Code = {
            type: 'code',
            lang,
            meta: null,
            value: codeLines.join('\n'),
          };
          replacements.push({
            parentChildren: children,
            startIdx: i,
            count: j - i,
            codeNode,
          });
          i = j;
        } else {
          i++;
        }
      }
    });

    // Apply replacements in reverse order to keep indices stable
    for (let r = replacements.length - 1; r >= 0; r--) {
      const { parentChildren, startIdx, count, codeNode } = replacements[r];
      parentChildren.splice(startIdx, count, codeNode);
    }
  };
}

// Keep the old export name for backward compatibility during migration
export const autoFenceCode = remarkAutoCode;
