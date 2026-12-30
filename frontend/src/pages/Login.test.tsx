import { act } from 'react';
import { JSDOM } from 'jsdom';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({
    login: vi.fn(),
    loginWithEntra: vi.fn(),
    entraEnabled: false,
    isAuthenticated: false,
    signedOutForInactivity: false,
  }),
}));

vi.mock('../config/env', () => ({
  default: {
    AUTH_MODE: 'password',
    SHOW_INTRO_BANNER: false,
    IDLE_TIMEOUT_MINUTES: 30,
  },
}));

import Login from './Login';

describe('login preview notice', () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeAll(() => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', {
      url: 'http://localhost/',
      pretendToBeVisual: true,
    });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'MouseEvent', 'localStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] });
    }
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  });

  beforeEach(() => {
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });

  it('shows the fixed preview warning', async () => {
    await act(async () => root.render(<MemoryRouter><Login /></MemoryRouter>));
    expect(host.querySelector('.login-preview-notice')?.textContent)
      .toBe('Preview version, not for production use.');
  });
});
