/**
 * Session Manager — handles session expiry detection and recovery.
 *
 * The core problem: EventSource (SSE) doesn't expose HTTP status codes,
 * so a 401 response looks identical to a network error. This module
 * provides a lightweight pre-flight auth check + periodic heartbeat
 * so the UI can detect expired sessions and redirect to login.
 */

import env from '../config/env';

type SessionExpiredCallback = () => void;

const SESSION_EXPIRED_EVENT = 'session-expired';

let heartbeatInterval: ReturnType<typeof setInterval> | null = null;
const listeners: Set<SessionExpiredCallback> = new Set();

/**
 * Broadcast a session-expired event to all listeners
 * and dispatch a DOM CustomEvent so unrelated components can listen too.
 */
export function broadcastSessionExpired(): void {
  console.warn('Session expired — broadcasting to listeners');
  listeners.forEach((cb) => {
    try { cb(); } catch (e) { console.error('Session expired callback error:', e); }
  });
  window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT));
}

/** Subscribe to session-expired events. Returns an unsubscribe function. */
export function onSessionExpired(callback: SessionExpiredCallback): () => void {
  listeners.add(callback);
  return () => { listeners.delete(callback); };
}

/**
 * Result of a session validity check.
 * - 'valid'           — session is active, proceed normally
 * - 'expired'         — 401/403, session has expired → redirect to login
 * - 'server-down'     — network error or 5xx, server unreachable
 */
export type SessionCheckResult = 'valid' | 'expired' | 'server-down';

/**
 * Lightweight auth check — hits the session endpoint and returns a
 * 3-state result so callers can distinguish "session expired" from
 * "server is unreachable".
 */
export async function checkSession(baseUrl: string): Promise<SessionCheckResult> {
  if (env.AUTH_DISABLED) return 'valid';
  try {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 5000); // 5s timeout
    
    const res = await fetch(`${baseUrl}/api/auth/check`, {
      credentials: 'include',
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
      signal: controller.signal,
    });
    clearTimeout(timeoutId);
    
    if (res.status === 401 || res.status === 403) return 'expired';
    if (!res.ok) return 'server-down'; // 5xx, 502 gateway, etc.
    const data = await res.json();
    return data.authenticated ? 'valid' : 'expired';
  } catch (err) {
    // Distinguish network errors from abort/timeout
    if (err instanceof DOMException && err.name === 'AbortError') {
      return 'server-down'; // Request timed out
    }
    
    // CORS errors on 401 responses manifest as TypeError.
    // If fetch throws (opaque response / CORS block), we can't tell
    // "session expired (401 without CORS headers)" from "server down".
    // In this ambiguous case, assume server-down — the SSE request
    // will also fail and its error handler will detect 401 properly
    // via EventSourcePolyfill which handles CORS differently.
    return 'server-down';
  }
}

/** Convenience wrapper — returns true only if session is definitively valid. */
export async function isSessionValid(baseUrl: string): Promise<boolean> {
  return (await checkSession(baseUrl)) === 'valid';
}

/**
 * Start a periodic heartbeat that checks if the session is still valid.
 * If it detects expiry, it broadcasts the event and stops the heartbeat.
 *
 * @param baseUrl  The API base URL (empty string for proxy mode)
 * @param intervalMs  How often to check (default: 2 minutes)
 */
export function startSessionHeartbeat(baseUrl: string, intervalMs = 2 * 60 * 1000): void {
  stopSessionHeartbeat(); // clear any existing heartbeat

  heartbeatInterval = setInterval(async () => {
    const result = await checkSession(baseUrl);
    if (result === 'expired') {
      broadcastSessionExpired();
      stopSessionHeartbeat();
    }
    // 'server-down' — do nothing, don't expire the session
  }, intervalMs);

  // Also check on tab visibility change (user returns to stale tab)
  document.addEventListener('visibilitychange', handleVisibility);
}

/** Stop the periodic heartbeat. */
export function stopSessionHeartbeat(): void {
  if (heartbeatInterval) {
    clearInterval(heartbeatInterval);
    heartbeatInterval = null;
  }
  document.removeEventListener('visibilitychange', handleVisibility);
}

// Internal: check session when user returns to the tab
let visibilityBaseUrl = '';
async function handleVisibility(): Promise<void> {
  if (document.visibilityState === 'visible') {
    const result = await checkSession(visibilityBaseUrl);
    if (result === 'expired') {
      broadcastSessionExpired();
      stopSessionHeartbeat();
    }
    // 'server-down' — silently ignore, server might come back
  }
}

/** Must be called once so the visibility handler knows which URL to use. */
export function setHeartbeatBaseUrl(url: string): void {
  visibilityBaseUrl = url;
}
