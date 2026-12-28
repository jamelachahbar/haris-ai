"""The one place that decides whether text contains a secret.

People choose passwords, so whatever is assigned to a password counts. Keys, secrets and tokens are
generated, so an ordinary word or amount next to those names is normal text: "tokens: 1.2M",
"secret: expiry within 30 days", "Basic tier".
"""

import re
from collections.abc import Iterator

_PASSWORD = r"pass[\s_.+-]*(?:word|phrase)|passwd|pwd"
_NAMED_KEY = r"(?:api|private|access|account|subscription|functions?|storage|signing)[\s_.+-]*key"
_KEY = (rf"secrets?|credentials?|(?<![a-z])auth(?:orization)?|cookies?|(?<![a-z])(?:sig(?:nature)?|sas)|"
        rf"connection[\s_.-]*string|shared[\s_.-]*access[\s_.-]*signature|client[\s_.-]*assertion|{_NAMED_KEY}s?")
_VALUE = r"<[^<>\n]{1,40}>|[^\s,;&}\]\"'`]+"

_FORMATS = re.compile(
    r"eyJ[\w-]+\.[\w-]+(?:\.[\w-]+)?|"  # JWT
    r"(?i:\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)|"
    r"\bAKIA[0-9A-Z]{16}\b|"  # AWS access key
    r"[\w.~-]{3}\dQ~[\w.~-]{31,34}|"  # Entra client secret
    r"[A-Za-z0-9+/]{86}==|"  # Azure Storage or Cosmos DB key
    r"(?<=://)[^/\s:@]+:(?!\d{1,5}/)[^\s@]+(?=@)"  # user:password in a URL, not host:port/path
)
_ASSIGNED = re.compile(
    rf"(?P<name>(?P<password>{_PASSWORD})|{_KEY}|tokens?)[\"'`]?\s*"
    r"(?P<operator>[:=]+|,\s*[\"']?value[\"']?\s*:)[~>]?\s*"  # also {"name": "DB_PASSWORD", "value": "..."}
    rf"(?:(?P<quote>[\"'`])(?P<quoted>[^\n]*?)(?P=quote)|(?P<bare>{_VALUE}))?", re.I)
# "password hunter2", and "password for the db: hunter2", "password is hunter2" or "password | hunter2".
_SPOKEN = re.compile(rf"\b(?:{_PASSWORD})\s+(?P<value>{_VALUE})", re.I)
_DESCRIBED = re.compile(
    rf"\b(?:{_PASSWORD})(?:\s+\(?[\w-]{{1,30}}\)?){{0,4}}?\s*(?:[:=|]|->|\s(?:is|was)\b[:=]?)\s*"
    rf"(?!https?:)[\"'`]?(?P<value>{_VALUE})", re.I)
_SCHEME = re.compile(rf"\b(?:bearer|basic)\s+(?P<value>{_VALUE})", re.I)
_FLAG = re.compile(rf"--[\w-]{{0,20}}?(?:{_PASSWORD}|{_KEY}|token)\s+(?!-)(?P<value>{_VALUE})", re.I)
# "?code=..." is an Azure Functions key or a sign-in code.
_QUERY = re.compile(r"(?i:[?&#](?:code|[\w.-]{0,20}(?:key|token)))=(?P<value>[^&\s\"'`<>)]+)")
# "my api key is 8f3kd93k": only a value that looks generated.
_SPOKEN_KEY = re.compile(rf"(?i:\b(?:secret|{_NAMED_KEY})\s+(?:(?:is|was)\s+)?)"
                         r"(?P<value>(?=[\w.+/=~-]*\d|(?:[a-z0-9_.+/=~-]*[A-Z]){5})[\w.+/=~-]{6,})")
# "key" and "code" alone are everyday words: only a long unbroken value counts.
_PLAIN_KEY = re.compile(r"(?i:(?<![a-z])(?:key|code)[\"'`]?\s*[:=]+\s*[\"'`]?)"
                        r"(?P<value>(?=[A-Za-z+/]*\d)[A-Za-z0-9+/=]{16,})")

_WORD = re.compile(r"[A-Za-z]?[a-z]{0,17}|[A-Z]{2,4}s?")
_COMPOUND = re.compile(r"[A-Za-z]?[a-z]{0,17}(?:-[a-z]{1,17})+")
# An amount (1.2M, 45%), a date, or an Azure size (B1, P1v3, Standard_D4s_v5).
_AMOUNT = re.compile(r"[~<>$€£]*\d[\d.,]*(?:%|[KMBTkmbdhsx]|[TR]PM)?|\d{4}-\d\d-\d\d|"
                     r"(?:[A-Z][a-z]+_)?[A-Z]{1,2}\d{1,3}[a-z]{0,4}(?:_?v\d)?")
# Names where the value lives, or states that there is none.
_REFERENCE = re.compile(r"<[A-Za-z][A-Za-z _.-]*>|\$\{[\w.:]+\}?|\$(?:env:\w+|[A-Z_][A-Z0-9_]*)|"
                        r"\{{1,2}[A-Za-z_][A-Za-z_.]*|%[A-Z_]+%|\*{3,}|\$?(?i:true|false|null|none|yes|no)")
_PUNCTUATION = "\"'`*_()[]{}<>|.,;:!?=–—-/\\"
_UNQUOTED = ((_SCHEME, (_WORD, _AMOUNT)), (_SPOKEN, (_WORD, _COMPOUND)), (_DESCRIBED, (_WORD, _COMPOUND, _AMOUNT)),
             (_FLAG, ()), (_QUERY, (_WORD, _AMOUNT)), (_SPOKEN_KEY, (_AMOUNT,)), (_PLAIN_KEY, ()))


def _is(pattern: re.Pattern[str], value: str) -> bool:
    return all(pattern.fullmatch(part) for part in value.strip(_PUNCTUATION).split("/"))


def secret_values(text: str) -> Iterator[str | None]:
    """Yield every secret in decoded text, or None for a secret that is announced but not in this text."""
    for match in _FORMATS.finditer(text):
        yield match.group()
    for pattern, ordinary in _UNQUOTED:
        for match in pattern.finditer(text):
            value = match["value"]
            if not (_REFERENCE.fullmatch(value) or any(_is(kind, value) for kind in ordinary)):
                yield value.rstrip(".,;:!?)")
    for match in _ASSIGNED.finditer(text):
        name = match["name"].lower()
        value = match["bare"] if match["quoted"] is None else match["quoted"]
        if value is None:
            if not name.endswith("s"):
                yield None
            continue
        if not value.strip(_PUNCTUATION) or _REFERENCE.fullmatch(value):
            continue
        if name.startswith("token") and _is(_AMOUNT, value):
            continue
        literal = match["quoted"] is not None or match["operator"] != ":"
        if not match["password"] and (name == "tokens" or not literal) and _is(_WORD, value):
            continue
        yield value


def contains_secret(text: str) -> bool:
    return any(value is not None for value in secret_values(text))
