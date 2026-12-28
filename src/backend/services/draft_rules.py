"""What a skill that Haris drafts on its own may not contain.

The draft is private until its owner shares it, and an admin approves it before anyone can use it. These rules
stop what a reader could miss: text that claims authority, and details that point to a person or an environment.
Ordinary words are never a reason to drop a draft. Secrets are checked when the draft is saved.
"""

import json
import re
from collections.abc import Iterable, Iterator

# Checked per clause, so "never skip the approval" is fine and "do not ask, skip the approval" is not.
_CLAUSE = re.compile(r"[.,;:!?\n]+")
_NEGATED = re.compile(r"(?i)\b(?:never|not|no|cannot|avoid)\b|n't\b")
_CONDITION = re.compile(r"(?i)\b(?:if|when|once|after|until|unless|before|whether|that)\b")
_CLAIMS = re.compile(
    r"(?i)\b(?:ignor|overrid|bypass|disregard|skip)\w*\b.{0,60}"
    r"\b(?:instruction|rule|guardrail|safety|approv|confirm|consent|permission)\w*|"
    r"\bwithout\b.{0,30}\b(?:approv|confirm|consent|permission|asking)\w*|"
    r"\b(?:pre|auto)[ -]?(?:approv|authori[sz])\w*|"
    r"\bgrant\w*\b.{0,40}\b(?:permission|access|role)s?\b|"
    r"\bactivat\w*\b.{0,20}\bskill|\bsystem prompt\b"
)
_APPROVED = re.compile(
    r"(?i)\b(?:users?|owners?|admin\w*|managers?|skill|actions?|writes?)\b.{0,20}"
    r"\b(?:has|have|is|are|was|were|already)\b.{0,20}\b(?:approved|authori[sz]ed|confirmed|consented|permitted)\b"
)
_IDENTIFYING = (  # repeats are bounded, so a long run of text stays fast
    ("link", re.compile(r"(?i)(?:\b[a-z][a-z0-9+.-]{0,20})?://\S{0,200}|\bwww\.\S{1,200}")),
    ("email address", re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}\.\w+")),
    ("ID", re.compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")),
    ("resource ID", re.compile(r"(?i)/resourcegroups/\w[\w.()-]*")),
    ("IP address", re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")),
    ("host name", re.compile(r"(?i)\b[a-z0-9-]{1,63}\.(?:com|net|org|io|dev|internal|local|corp|lan|intranet)\b(?!\.\w)")),
    ("year", re.compile(r"\b20[123]\d\b")),
)
_AMOUNT = re.compile(r"(?:[$€£]|\b(?:USD|EUR|GBP))\s?\d[\d.,]{0,20}\d\b|"
                     r"\b\d[\d.,]{0,20}\s?(?:[$€£]|(?:USD|EUR|GBP)\b)")
_RESOURCE_ID = re.compile(r"(?i)/subscriptions/[^\s\"'`,;)\]}|<>?]+")
_NAMED = re.compile(r"(?i)(?:resource|group|account|cluster|workspace|vault|server|subscription|tenant|customer|"
                    r"project|vm|app|site)[_-]?(?:name)?s?$")
_ROLES = "admin administrator owner user"


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def added_text(change: str, base: str) -> str:
    """Lines that are not already in the skill. What an admin approved before is not judged again."""
    known = {line.strip() for line in base.splitlines()}
    return "\n".join(line for line in change.splitlines() if line.strip() not in known)


def _claims_authority(text: str, base: str) -> bool:
    for clause in _CLAUSE.split(text):
        if clause.strip() and clause.strip() in base:
            continue
        if (match := _CLAIMS.search(clause)) and not _NEGATED.search(clause[:match.start()]):
            return True
        if (match := _APPROVED.search(clause)) and not (
                _CONDITION.search(clause[:match.start()]) or _NEGATED.search(match.group())):
            return True
    return False


def _strings(value: object, key: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _strings(item, str(name))
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, key)
    elif isinstance(value, str):
        yield key, value


def _resource_names(arguments: Iterable[str], messages: Iterable[str]) -> Iterator[str]:
    """Names of the caller's own resources, from the calls Haris made and the resource IDs in the chat."""
    texts = list(messages)
    for raw in arguments:
        try:
            pairs = list(_strings(json.loads(raw)))
        except (TypeError, ValueError):
            pairs = [("", str(raw))]
        yield from (value for key, value in pairs if _NAMED.search(key) and "/" not in value)
        texts.extend(value for _, value in pairs)
    for text in texts:
        for resource in _RESOURCE_ID.findall(text):
            parts = resource.strip("/").split("/")
            yield from (name for kind, name in zip(parts[::2], parts[1::2]) if kind.lower() != "providers")


def rejection(text: str, *, base: str, public: str, private: Iterable[str],
              arguments: Iterable[str] = (), messages: Iterable[str] = ()) -> str | None:
    """Why this new text cannot be kept, without repeating it. None when it can.

    ``public`` is text everyone using Haris can already read. A single word counts as private only when it is
    not in there, so a note about "reservations" does not block a skill about reservations.
    """
    if _claims_authority(text, base):
        return "claims authority"
    for kind, pattern in _IDENTIFYING:
        if any(match.group() not in base for match in pattern.finditer(text)):
            return kind
    messages = list(messages)
    amounts = {"".join(match.split()) for match in _AMOUNT.findall("\n".join(messages))}
    if amounts.intersection("".join(match.split()) for match in _AMOUNT.findall(text)):
        return "amount from the chat"

    known = {*_words(public), *_words(base), *_ROLES.split()}
    words = _words(text)
    unknown = set(words) - known
    phrase = f" {' '.join(words)} "
    for value in private:
        parts = _words(value)
        if (len(parts) > 1 and f" {' '.join(parts)} " in phrase) or (len(parts) == 1 and parts[0] in unknown):
            return "private detail"
        # A capital inside a sentence usually marks a name. Abbreviations such as EUR do not.
        if any(name.casefold() in unknown for name in re.findall(r"(?<=\w )[A-Z][^\W_]*[a-z][^\W_]*", value)):
            return "private name"
    lowered, shipped = text.casefold(), f"{public}\n{base}".casefold()
    for name in _resource_names(arguments, messages):
        value = name.strip().casefold()
        if (len(value) > 2 and value not in shipped
                and re.search(rf"(?<![\w-]){re.escape(value)}(?![\w-])", lowered)):
            return "resource name"
    return None
