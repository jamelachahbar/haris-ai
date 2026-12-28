// @vitest-environment jsdom

import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { FluentProvider, webLightTheme } from '@fluentui/react-components';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { IDLE_WARNING_MS, idleState, lastActivity, recordActivity, setWorkInProgress } from '../utils/idleActivity';

const auth = vi.hoisted(() => ({ signOutForInactivity: vi.fn(), logout: vi.fn(), user: { username: 'u' } as unknown }));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../config/env', () => ({ default: { IDLE_TIMEOUT_MINUTES: 30, AUTH_DISABLED: false } }));

import IdleTimeoutGuard from './IdleTimeoutGuard';

const MINUTE = 60_000;
let container: HTMLDivElement;
let root: Root;

describe('idleState', () => {
  it('warns in the last two minutes and expires at the timeout', () => {
    expect(idleState(0, 0, 30 * MINUTE).phase).toBe('active');
    expect(idleState(30 * MINUTE - IDLE_WARNING_MS, 0, 30 * MINUTE).phase).toBe('warning');
    expect(idleState(30 * MINUTE, 0, 30 * MINUTE)).toEqual({ phase: 'expired', remainingMs: 0 });
  });

  it('shortens the warning for very short timeouts', () => {
    expect(idleState(0, 0, 2 * MINUTE).phase).toBe('active');
    expect(idleState(MINUTE, 0, 2 * MINUTE).phase).toBe('warning');
  });
});

describe('IdleTimeoutGuard', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-08T09:00:00Z'));
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    localStorage.clear();
    auth.signOutForInactivity.mockReset();
    auth.logout.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => root.render(createElement(FluentProvider, { theme: webLightTheme }, createElement(IdleTimeoutGuard))));
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    setWorkInProgress('chat-stream', false);
    vi.useRealTimers();
  });

  const advance = (ms: number) => act(() => { vi.advanceTimersByTime(ms); });
  const button = (name: string) => [...document.querySelectorAll('button')].find((b) => b.textContent === name);

  it('warns, then signs out after the timeout without activity', () => {
    advance(28 * MINUTE + 1_000);
    expect(document.body.textContent).toContain('Are you still there?');
    expect(auth.signOutForInactivity).not.toHaveBeenCalled();
    advance(2 * MINUTE);
    expect(auth.signOutForInactivity).toHaveBeenCalledTimes(1);
  });

  it('keeps the session when the user chooses to stay signed in', () => {
    advance(29 * MINUTE);
    act(() => { button('Stay signed in')!.click(); });
    advance(10 * MINUTE);
    expect(auth.signOutForInactivity).not.toHaveBeenCalled();
    expect(document.body.textContent).not.toContain('Are you still there?');
  });

  it('ignores passive movement while the warning is open', () => {
    advance(29 * MINUTE);
    act(() => { window.dispatchEvent(new Event('pointermove')); });
    advance(MINUTE + 1_000);
    expect(auth.signOutForInactivity).toHaveBeenCalledTimes(1);
  });

  it('treats activity in another tab and a streaming answer as activity', () => {
    advance(20 * MINUTE);
    recordActivity(true, Date.now());
    advance(20 * MINUTE);
    expect(lastActivity(0)).toBeGreaterThan(0);
    setWorkInProgress('chat-stream', true);
    advance(60 * MINUTE);
    expect(auth.signOutForInactivity).not.toHaveBeenCalled();
  });
});
