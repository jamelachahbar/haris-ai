const THEME_HINT = '<meta name="haris-theme" content="">';

/** Fill the Haris widget bridge's theme placeholder so the widget knows the
 * host theme synchronously, before its own scripts pick colors. */
export function withWidgetThemeHint(html: string, theme: string): string {
  if (theme !== 'light' && theme !== 'dark') return html;
  return html.replace(THEME_HINT, `<meta name="haris-theme" content="${theme}">`);
}
