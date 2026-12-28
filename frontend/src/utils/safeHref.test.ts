import { describe, expect, it } from 'vitest';
import { safeHref } from './safeHref';

describe('safeHref', () => {
  it('keeps https links', () => {
    expect(safeHref('https://github.com/contoso/platform/pull/26')).toBe('https://github.com/contoso/platform/pull/26');
    expect(safeHref('  https://github.com/a/b  ')).toBe('https://github.com/a/b');
  });

  it.each([
    'javascript:alert(1)',
    ' JavaScript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'http://github.com/a/b',
    '//evil.example/x',
    '/relative',
    'https://',
    '',
    null,
    undefined,
    42,
  ])('drops %s', (value) => {
    expect(safeHref(value)).toBeUndefined();
  });
});
