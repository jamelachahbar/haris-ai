// @vitest-environment jsdom

import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import SessionsPanel from './SessionsPanel';

const api = vi.hoisted(() => ({ browse: vi.fn(), search: vi.fn(), scroll: vi.fn() }));
vi.mock('../api/platformApi', () => ({ sessionsApi: api }));

describe('session search snippets', () => {
  beforeAll(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({
      matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {},
    }));
  });

  afterAll(() => vi.unstubAllGlobals());

  it('renders untrusted snippets as literal text', async () => {
    const snippets = [
      '<img src=x onerror="window.snippetExecuted=true"><script>window.snippetExecuted=true</script>',
      '&lt;img src=x onerror=alert(1)&gt; &amp; &#60;script&#62;',
      'Literal [brackets] and [[nested]] content',
      'A normal search result with matching words.',
    ];
    api.browse.mockResolvedValue({ sessions: [] });
    api.search.mockResolvedValue({ hits: snippets.map((snippet, index) => ({ session_id: `session-${index}`, snippet })) });
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    try {
      await act(async () => root.render(createElement(SessionsPanel)));
      const searchTab = [...host.querySelectorAll<HTMLElement>('.fui-Tab__content')]
        .find(content => content.textContent === 'Search')?.closest<HTMLElement>('[role="tab"]');
      expect(searchTab).toBeTruthy();
      await act(async () => searchTab!.click());
      const input = host.querySelector('input')!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'query');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      const searchButton = [...host.querySelectorAll<HTMLButtonElement>('button:not([role="tab"])')]
        .find(button => button.textContent === 'Search');
      expect(searchButton?.disabled).toBe(false);
      await act(async () => searchButton!.click());

      expect(api.search).toHaveBeenCalledWith('query', 5);
      const rendered = [...host.querySelectorAll('.session-snippet')];
      expect(rendered.map(element => element.textContent)).toEqual(snippets);
      expect(rendered.every(element => element.children.length === 0)).toBe(true);
      expect((window as Window & { snippetExecuted?: boolean }).snippetExecuted).toBeUndefined();
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});