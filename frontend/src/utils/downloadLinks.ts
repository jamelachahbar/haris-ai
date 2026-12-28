/** Resolve only Haris export endpoints; never turn arbitrary wrappers into redirects. */
export function resolveDownloadLink(
  href: string | undefined,
  uiOrigin: string,
  backendBase: string,
): { href: string | undefined; filename?: string } {
  const unchanged = { href };
  if (!href) return unchanged;

  // Check the raw path too: URL parsing otherwise normalizes traversal and backslashes.
  const parse = (value: string): URL | undefined => {
    if (/[\\\s]/.test(value) || /^https?:\/\/[^/?#]*@/i.test(value)) return undefined;
    const raw = /^(?:https?:\/\/[^/?#]+)?(\/[^?#]*)?(?:\?[^#]*)?(?:#.*)?$/i.exec(value);
    if (!raw || (!/^https?:\/\//i.test(value) && !value.startsWith('/')) || value.startsWith('//')) return undefined;
    try {
      const url = new URL(value, uiOrigin);
      if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== (raw[1] || '/')) return undefined;
      return url;
    } catch {
      return undefined;
    }
  };

  const backend = parse(backendBase || uiOrigin);
  const link = parse(href);
  if (!backend || backend.search || backend.hash || !link) return unchanged;

  let destination = href;
  let url = link;
  if (link.origin === uiOrigin && link.pathname === '/api/redirect') {
    const targets = link.searchParams.getAll('url');
    if (link.hash || targets.length !== 1 || [...link.searchParams.keys()].some(key => key !== 'url')) return unchanged;
    const target = targets[0];
    const parsed = parse(target);
    if (!/^https?:\/\//i.test(target) || !parsed || parsed.origin !== backend.origin) return unchanged;
    destination = target;
    url = parsed;
  }

  const match = /^\/api\/download\/([a-z0-9][a-z0-9._-]*\.(?:csv|json))$/i.exec(url.pathname);
  if (!match || match[1].includes('..') || url.hash || (url.origin !== backend.origin && url.origin !== uiOrigin)) return unchanged;

  if (url.origin === uiOrigin && url.origin !== backend.origin) {
    // Copy the raw suffix, not URLSearchParams, so signed query bytes remain untouched.
    const suffix = destination.slice(destination.indexOf('/api/download/'));
    destination = `${backend.href.replace(/\/$/, '')}${suffix}`;
  }
  return { href: destination, filename: match[1] };
}
