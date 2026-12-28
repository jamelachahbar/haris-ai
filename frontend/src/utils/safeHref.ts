/**
 * Return `url` only when it is an absolute `https://` link, else `undefined`.
 *
 * Links in Preflight data come from workflow reports. The hub validates them on ingest, but the
 * panel never renders a `javascript:`, `data:` or other scheme as an href, even from older data.
 */
export function safeHref(url: unknown): string | undefined {
  if (typeof url !== 'string') return undefined;
  const value = url.trim();
  if (!value.toLowerCase().startsWith('https://')) return undefined;
  try {
    return new URL(value).protocol === 'https:' ? value : undefined;
  } catch {
    return undefined;
  }
}
