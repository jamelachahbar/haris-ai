const CHART_ID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png$/i;
const APPROVED_IMAGE_HOSTS = new Set(['learn.microsoft.com', 'docs.microsoft.com', 'azure.microsoft.com', 'microsoft.com']);

export function isBlockedChartUrl(source: string, baseUrl: string, backendUrl = baseUrl): boolean {
  try {
    const url = new URL(source, baseUrl);
    const trustedOrigins = new Set([new URL(baseUrl).origin, new URL(backendUrl || baseUrl, baseUrl).origin]);
    if (url.protocol === 'data:') return !source.toLowerCase().startsWith('data:image/');
    if (url.protocol === 'blob:') return !trustedOrigins.has(url.origin);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return true;
    if (url.pathname === '/api/proxy/image' && url.searchParams.has('url')) {
      if (!trustedOrigins.has(url.origin)) return true;
      const target = new URL(url.searchParams.get('url')!);
      return target.protocol !== 'https:' || !!target.username || !!target.password
        || !!target.port || !APPROVED_IMAGE_HOSTS.has(target.hostname);
    }
    return !trustedOrigins.has(url.origin) && (url.protocol !== 'https:' || !!url.port || !APPROVED_IMAGE_HOSTS.has(url.hostname));
  } catch {
    return true;
  }
}

export function rewriteMcpResourceHtml(html: string, backendBaseUrl: string): string {
  const backendBase = backendBaseUrl.replace(/\/+$/, '');
  const resourceDocument = new DOMParser().parseFromString(html, 'text/html');

  for (const element of resourceDocument.querySelectorAll('img[src], source[src], image[href]')) {
    const attribute = element.hasAttribute('src') ? 'src' : 'href';
    const source = element.getAttribute(attribute);
    if (!source) continue;

    let sourceUrl: URL;
    try {
      sourceUrl = new URL(source, backendBase);
    } catch {
      continue;
    }
    if (sourceUrl.protocol !== 'http:' && sourceUrl.protocol !== 'https:') continue;

    const chartMatch = sourceUrl.pathname.match(/^\/(?:api\/)?charts\/([^/]+)$/i);
    if (chartMatch && CHART_ID_PATTERN.test(chartMatch[1])) {
      element.setAttribute(attribute, `${backendBase}/api/charts/${chartMatch[1]}`);
    } else if (isBlockedChartUrl(source, backendBase)) {
      element.removeAttribute(attribute);
    }
  }

  return `<!DOCTYPE html>${resourceDocument.documentElement.outerHTML}`;
}