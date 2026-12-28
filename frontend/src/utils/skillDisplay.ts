import type { SkillCheck, SkillScore } from '../api/platformApi';

export type SkillStatus = 'Needs attention' | 'Too broad' | 'Unused' | 'Not used yet'
  | 'Not enough data' | 'Working well' | 'Mixed';

export const RATINGS_NEEDED = 5;

const words: Record<string, string> = {
  ai: 'AI', aks: 'AKS', aro: 'ARO', azure: 'Azure', finops: 'FinOps',
  kpis: 'KPIs', kql: 'KQL', mcp: 'MCP', vm: 'VM',
};

export function skillTitle(name: string): string {
  return name.split('-').map((word, index) => words[word]
    ?? (index ? word : word.charAt(0).toUpperCase() + word.slice(1))).join(' ');
}

export function countOf(total: number, noun: string): string {
  return `${total} ${noun}${total === 1 ? '' : 's'}`;
}

export function positivePct({ up, down, positive_pct }: SkillScore): number | null {
  return up + down >= RATINGS_NEEDED && Number.isFinite(positive_pct) ? positive_pct : null;
}

export function skillStatus(score: SkillScore): SkillStatus {
  if (score.needs_attention) return 'Needs attention';
  if (score.too_broad) return 'Too broad';
  if (score.unused) return 'Unused';
  if (score.never_used) return 'Not used yet';
  const positive = positivePct(score);
  if (positive === null) return 'Not enough data';
  return positive >= 80 ? 'Working well' : 'Mixed';
}

export function statusReason(score: SkillScore): string {
  const { chats, ai_checks: { problem }, too_broad, unused, never_used } = score;
  const positive = positivePct(score);
  const reasons = [never_used ? 'Your team has not used this skill yet.' : `Used in ${countOf(chats, 'chat')}.`];
  if (unused) reasons.push('It has been idle for 180 days or more.');
  if (problem) reasons.push(`Automatic checks found ${countOf(problem, 'problem')}.`);
  if (too_broad) reasons.push('Haris often opens it without needing it.');
  if (positive !== null) reasons.push(`${positive}% of ratings are positive.`);
  else if (!never_used) reasons.push('There are not enough ratings to know how well it helps.');
  return reasons.join(' ');
}

export function problemText(kind: SkillCheck['kind']): string {
  switch (kind) {
    case 'missing_step': return 'Haris skipped a step this skill asks for.';
    case 'failed_step': return 'A step in this skill did not work.';
    case 'incorrect_step': return 'Haris used a step in the wrong way, or the step is out of date.';
    default: return 'The automatic check found a problem.';
  }
}

/** Accepts timestamps and plain dates. Plain dates are UTC days and must not shift in the local time zone. */
export function formatDay(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return 'Unknown';
  return date.toLocaleDateString(undefined, {
    day: 'numeric', month: 'short',
    year: date.getFullYear() === new Date().getFullYear() ? undefined : 'numeric',
    timeZone: value.length === 10 ? 'UTC' : undefined,
  });
}
