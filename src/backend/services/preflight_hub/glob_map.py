"""Parse a repository-glob map setting (``PREFLIGHT_VIEWERS``, ``PREFLIGHT_REPO_SCOPES``).

Two spellings are accepted:

- JSON: ``{"owner/web-*": ["a", "b"], "owner/*": ["c"]}``
- Plain text, which survives ``azd env set`` and Bicep without quoting:
  ``owner/web-*=a,b;owner/*=c``

Order is kept, so the first matching glob wins in both. Returns ``None`` when the value is
malformed, so callers can fail closed.
"""

from __future__ import annotations

import json


def parse_glob_map(raw: str) -> dict[str, list[str]] | None:
    raw = raw.strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            mapping = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(mapping, dict):
            return None
        return {str(k): [str(v) for v in (vals if isinstance(vals, list) else [vals])]
                for k, vals in mapping.items()}
    result: dict[str, list[str]] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        glob, sep, values = part.partition("=")
        glob = glob.strip()
        if not sep or not glob:
            return None
        result[glob] = [v.strip() for v in values.split(",") if v.strip()]
    return result
