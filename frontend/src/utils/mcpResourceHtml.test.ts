import { JSDOM } from 'jsdom';
import { afterEach, describe, expect, it } from 'vitest';
import { isBlockedChartUrl, rewriteMcpResourceHtml } from './mcpResourceHtml';

const originalDomParser = globalThis.DOMParser;

afterEach(() => {
  Object.defineProperty(globalThis, 'DOMParser', { configurable: true, value: originalDomParser });
});

describe('rewriteMcpResourceHtml', () => {
  it.each([
    ['/api/charts/image.png', false],
    ['https://api.example/api/charts/image.png', false],
    ['https://learn.microsoft.com/image.png', false],
    ['data:image/png;base64,abc', false],
    ['https://untrusted.example/image.png', true],
    ['https://api.example/api/proxy/image?url=https%3A%2F%2Funtrusted.example%2Fimage.png', true],
    ['https://untrusted.example/api/proxy/image?url=https%3A%2F%2Flearn.microsoft.com%2Fimage.png', true],
  ])('applies the image-origin policy to %s', (source, blocked) => {
    expect(isBlockedChartUrl(source, 'https://ui.example', 'https://api.example')).toBe(blocked);
  });

  it('routes internal chart images through the backend and removes blocked CDN images', () => {
    const dom = new JSDOM();
    Object.defineProperty(globalThis, 'DOMParser', { configurable: true, value: dom.window.DOMParser });
    const html = '<html><body><img src="http://antvis.internal:1122/charts/12345678-1234-1234-1234-123456789abc.png"><img src="/api/charts/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.png"><img src="https://untrusted.example/chart.png?x=1"><img src="https://learn.microsoft.com/logo.png"></body></html>';

    const rewritten = rewriteMcpResourceHtml(html, 'https://haris.example/');

    expect(rewritten).toContain('src="https://haris.example/api/charts/12345678-1234-1234-1234-123456789abc.png"');
    expect(rewritten).toContain('src="https://haris.example/api/charts/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.png"');
    expect(rewritten).not.toContain('untrusted.example');
    expect(rewritten).toContain('src="https://learn.microsoft.com/logo.png"');
  });
});