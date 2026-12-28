// @vitest-environment jsdom

import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { FluentProvider, webLightTheme } from '@fluentui/react-components';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ActionConfirmation from './ActionConfirmation';

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

function renderDialog(resolve = vi.fn(), onDismiss = vi.fn()) {
  act(() => {
    root.render(createElement(FluentProvider, { theme: webLightTheme },
      createElement(ActionConfirmation, {
        request: { id: 'req-1', actionName: 'query_costs', args: { scope: 'subscription' }, description: 'Haris wants to run query_costs', resolve },
        onDismiss,
      })));
  });
  return { resolve, onDismiss };
}

function button(name: string) {
  return [...document.querySelectorAll('button')].find(item => item.textContent === name) as HTMLButtonElement;
}

describe('ActionConfirmation', () => {
  it('keeps the request pending when dismissed with Escape or Decide later', () => {
    const { resolve, onDismiss } = renderDialog();
    act(() => { document.activeElement?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    act(() => { button('Decide later').click(); });
    expect(onDismiss).toHaveBeenCalledTimes(2);
    expect(resolve).not.toHaveBeenCalled();
  });

  it('records explicit decisions', () => {
    const { resolve } = renderDialog();
    act(() => { button('Reject').click(); });
    act(() => { button('Approve').click(); });
    expect(resolve.mock.calls).toEqual([[false], [true]]);
  });
});
