"""Validation for model-generated widget HTML (render_widget tool).

The browser sandbox is the security boundary: widgets render in an
``allow-scripts`` iframe on an opaque origin, behind a CSP that only allows
the CDNs below and blocks network calls. This validator is the quality gate
in front of it. It rejects output that would break, misbehave, or try to
reach outside the widget, and returns errors the model can act on, so a bad
widget comes back to the model for a retry instead of reaching the user.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

MAX_WIDGET_CHARS = 60_000

# Hosts a widget may load scripts, styles, or fonts from. Mirrored into the
# widget's declared CSP (see WIDGET_CSP) so the browser enforces the same list.
ALLOWED_SCRIPT_HOSTS = ("cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com")
ALLOWED_STYLE_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com")
ALLOWED_HOSTS = ALLOWED_SCRIPT_HOSTS + ALLOWED_STYLE_HOSTS

# Declared CSP for every widget. connectDomains is empty, so fetch/XHR/
# WebSocket are blocked by the browser even if the token checks are evaded.
WIDGET_CSP = {"resourceDomains": [f"https://{h}" for h in ALLOWED_HOSTS], "connectDomains": []}

_FORBIDDEN_TAGS = {
    "iframe": "Nested frames are not allowed.",
    "frame": "Nested frames are not allowed.",
    "object": "<object> is not allowed.",
    "embed": "<embed> is not allowed.",
    "base": "<base> is not allowed.",
    "form": "Forms are not allowed; use inputs with JavaScript handlers instead.",
}

# (pattern, message). Matched case-insensitively against the full HTML.
_FORBIDDEN_CODE = [
    (r"\bfetch\s*\(", "Network calls (fetch) are not allowed. Embed the data in the widget."),
    (r"\bXMLHttpRequest\b", "Network calls (XMLHttpRequest) are not allowed. Embed the data in the widget."),
    (r"\bWebSocket\b|\bEventSource\b|sendBeacon", "Network connections are not allowed. Embed the data in the widget."),
    (r"\blocalStorage\b|\bsessionStorage\b|\bindexedDB\b", "Browser storage is not available. Keep state in variables."),
    (r"document\s*\.\s*cookie", "document.cookie is not allowed."),
    (r"\beval\s*\(|\bnew\s+Function\s*\(", "eval / new Function are not allowed."),
    (r"\bwindow\s*\.\s*top\b|\btop\s*\.\s*location\b|\bparent\s*\.\s*location\b", "Do not access or navigate the parent page. Use haris.sendPrompt() for follow-ups."),
    (r"\bwindow\s*\.\s*open\s*\(", "window.open is not allowed."),
    (r"requestFullscreen", "Fullscreen is not available. Offer an expanded-layout toggle instead."),
    (r"position\s*:\s*fixed", "position: fixed collapses the frame. Use normal document flow."),
    (r"<meta[^>]+http-equiv\s*=\s*[\"']?refresh", "Meta refresh is not allowed."),
]

_URL_IN_ATTR = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_CSS_IMPORT_URL = re.compile(r"""@import\s+(?:url\()?\s*["']?([^"')\s;]+)""", re.IGNORECASE)


def _host_allowed(url: str, allowed: tuple[str, ...]) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "") in allowed


def validate_widget_html(html: str) -> list[str]:
    """Return a list of problems with *html*; an empty list means it is valid."""
    errors: list[str] = []

    if not isinstance(html, str) or not html.strip():
        return ["The widget HTML is empty."]
    if len(html) > MAX_WIDGET_CHARS:
        errors.append(
            f"The widget is {len(html):,} characters; the limit is {MAX_WIDGET_CHARS:,}. "
            "Simplify it, aggregate the data, or show fewer points."
        )

    lowered = html.lower()
    for tag, message in _FORBIDDEN_TAGS.items():
        if re.search(rf"<{tag}[\s>/]", lowered):
            errors.append(message)

    for pattern, message in _FORBIDDEN_CODE:
        if re.search(pattern, html, re.IGNORECASE) and message not in errors:
            errors.append(message)

    for match in _URL_IN_ATTR.finditer(html):
        url = match.group(1).strip()
        if url.startswith(("data:", "#")) or url.lower().startswith("javascript:void"):
            continue
        if url.lower().startswith("javascript:"):
            errors.append("javascript: URLs are not allowed; attach event handlers in script.")
            continue
        if not _host_allowed(url, ALLOWED_HOSTS):
            errors.append(
                f"'{url[:80]}' is not an allowed source. Load libraries only from "
                f"{', '.join(ALLOWED_SCRIPT_HOSTS)} over https; embed images as data: URIs or draw them in SVG."
            )

    for match in _CSS_IMPORT_URL.finditer(html):
        url = match.group(1).strip()
        if not _host_allowed(url, ALLOWED_STYLE_HOSTS):
            errors.append(f"CSS @import of '{url[:80]}' is not allowed; only Google Fonts may be imported.")

    if html.count("<script") != html.count("</script>"):
        errors.append("Unbalanced <script> tags; the HTML looks truncated.")

    return errors
