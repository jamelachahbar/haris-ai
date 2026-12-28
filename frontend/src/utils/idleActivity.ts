/** Inactivity tracking shared across tabs (localStorage) so activity in one tab keeps the others signed in. */

const LAST_ACTIVITY_KEY = 'haris.lastActivity';
const WRITE_THROTTLE_MS = 5_000;
export const IDLE_WARNING_MS = 2 * 60_000;

const workInProgress = new Set<string>();
let lastWrite = 0;

export function recordActivity(force = false, now = Date.now()): void {
  if (!force && now - lastWrite < WRITE_THROTTLE_MS) return;
  lastWrite = now;
  try {
    localStorage.setItem(LAST_ACTIVITY_KEY, String(now));
  } catch {
    /* storage unavailable: the guard falls back to this tab's own clock */
  }
}

export function lastActivity(fallback: number): number {
  try {
    const value = Number(localStorage.getItem(LAST_ACTIVITY_KEY));
    return Number.isFinite(value) && value > 0 ? value : fallback;
  } catch {
    return fallback;
  }
}

/** Long-running work (a streaming answer) counts as activity so it is never cut off. */
export function setWorkInProgress(key: string, active: boolean): void {
  if (active) workInProgress.add(key);
  else workInProgress.delete(key);
}

export function hasWorkInProgress(): boolean {
  return workInProgress.size > 0;
}

export type IdleState = { phase: 'active' | 'warning' | 'expired'; remainingMs: number };

export function idleState(now: number, last: number, timeoutMs: number): IdleState {
  const remainingMs = Math.max(0, last + timeoutMs - now);
  if (remainingMs === 0) return { phase: 'expired', remainingMs };
  return { phase: remainingMs <= Math.min(IDLE_WARNING_MS, timeoutMs / 2) ? 'warning' : 'active', remainingMs };
}
