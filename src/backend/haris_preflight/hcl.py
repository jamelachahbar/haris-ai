"""Read a Terraform (azurerm) configuration directory directly, without `terraform plan`.

This is the zero-setup Terraform mode. It evaluates what is knowable from the
source alone: variable defaults, ``.tfvars`` overrides, ``locals``, ``count``,
``for_each`` over literal collections, local modules and a few trivial
functions. Everything else (attributes of other resources, data sources,
remote modules, unsupported functions) becomes :class:`Unknown`, so a resource
whose SKU depends on such a value is priced as unknown, never as zero.

Each resource is mapped with the same ``_tf_to_arm`` mapper the plan-JSON mode
uses, so pricing is identical once the attributes are known.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .arm_eval import Unknown, is_unknown
from .model import Resource, normalize_region
from .resolve import ResolveError, _tf_to_arm

_META_ARGS = {"count", "for_each", "depends_on", "lifecycle", "provider", "provisioner", "connection", "dynamic"}
_MODULE_META = {"source", "version", "count", "for_each", "providers", "depends_on"}
_MAX_MODULE_DEPTH = 16

# ── python-hcl2 access ───────────────────────────────────────────────────

_QUOTED: bool | None = None  # python-hcl2 >= 8 keeps the quotes around string literals


def _hcl2():
    try:
        import hcl2
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ResolveError("Terraform HCL input needs python-hcl2: pip install 'haris-preflight[hcl]'") from exc
    global _QUOTED
    if _QUOTED is None:
        _QUOTED = hcl2.loads('a = "b"\n').get("a") == '"b"'
    return hcl2


def _parse_file(path: Path) -> dict:
    hcl2 = _hcl2()
    try:
        with path.open(encoding="utf-8") as handle:
            return hcl2.load(handle)
    except Exception as exc:  # python-hcl2 raises lark errors of several types
        raise ResolveError(f"Could not parse {path.name}: {str(exc).strip()[:300]}") from exc


def _key(name: Any) -> str:
    name = str(name)
    if len(name) >= 2 and name[0] == name[-1] == '"':
        return name[1:-1]
    return name


def _blocks(parsed: dict, kind: str) -> list[dict]:
    value = parsed.get(kind) or []
    return value if isinstance(value, list) else [value]


# ── Expression evaluation ────────────────────────────────────────────────

class _EvalError(Exception):
    pass


class _ResourceRef:
    """`type.name` or `type.name[index]`, waiting for an attribute."""

    def __init__(self, tf_type: str, name: str, index: Any = None):
        self.tf_type, self.name, self.index = tf_type, name, index


_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<ident>[A-Za-z_][A-Za-z0-9_-]*)
  | (?P<op>\.\.\.|==|!=|<=|>=|&&|\|\||=>|[-+*/%<>!?:.,()\[\]{}=])
""", re.X)


def _scan_string(text: str, i: int) -> int:
    """Index just past the closing quote of the string starting at text[i] == '"'."""
    i += 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return i + 1
        if text.startswith("$${", i) or text.startswith("%%{", i):
            i += 3
            continue
        if text.startswith("${", i) or text.startswith("%{", i):
            i = _scan_braces(text, i + 1)
            continue
        i += 1
    raise _EvalError("unterminated string")


def _scan_braces(text: str, i: int) -> int:
    """text[i] == '{': index just past the matching '}'."""
    depth = 0
    while i < len(text):
        ch = text[i]
        if ch == '"':
            i = _scan_string(text, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise _EvalError("unbalanced braces")


def _tokenize(text: str) -> list[tuple[str, Any]]:
    tokens, i = [], 0
    while i < len(text):
        if text[i] == '"':
            end = _scan_string(text, i)
            tokens.append(("str", text[i + 1:end - 1]))
            i = end
            continue
        m = _TOKEN.match(text, i)
        if not m:
            raise _EvalError(f"unexpected {text[i]!r}")
        kind = m.lastgroup
        if kind != "ws":
            tokens.append((kind, m.group()))
        i = m.end()
    tokens.append(("end", None))
    return tokens


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), text)


def _to_str(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (str, int, float)):
        return str(value)
    raise _EvalError(f"cannot interpolate {type(value).__name__}")


class _Scope:
    def __init__(self, module: _Module, count_index: Any = None, each: tuple[Any, Any] | None = None):
        self.module, self.count_index, self.each = module, count_index, each

    # Entry points -----------------------------------------------------------

    def value(self, raw: Any) -> Any:
        """Evaluate a value as python-hcl2 returns it."""
        if isinstance(raw, dict):
            return {_key(k): self.value(v) for k, v in raw.items() if not str(k).startswith("__")}
        if isinstance(raw, list):
            return [self.value(v) for v in raw]
        if not isinstance(raw, str):
            return raw
        try:
            if _QUOTED:
                if len(raw) >= 2 and raw[0] == raw[-1] == '"':
                    body = raw[1:-1]
                    if body.startswith("<<"):  # heredoc: "<<EOT\n...\nEOT"
                        lines = body.split("\n")
                        body = "\n".join(lines[1:-1]) + ("\n" if len(lines) > 2 else "")
                        return self.template(body, escaped=False)
                    return self.template(body, escaped=True)
                if raw.startswith("${") and _scan_braces(raw, 1) == len(raw):
                    return self.expr(raw[2:-1])
                return self.expr(raw)
            if raw.startswith("${") and _scan_braces(raw, 1) == len(raw):
                return self.expr(raw[2:-1])
            return self.template(raw, escaped=False)
        except (_EvalError, RecursionError) as exc:
            return Unknown(f"expression not evaluated: {exc}")

    def expr(self, text: str) -> Any:
        text = text.strip()
        if text.startswith("~"):
            text = text[1:]
        if text.endswith("~"):
            text = text[:-1]
        parser = _Parser(_tokenize(text), self)
        result = parser.expression()
        if parser.peek()[0] != "end":
            raise _EvalError(f"unexpected {parser.peek()[1]!r}")
        return self.finish(result)

    def template(self, body: str, escaped: bool) -> Any:
        parts: list[Any] = []
        i, literal = 0, ""
        while i < len(body):
            if body.startswith("$${", i) or body.startswith("%%{", i):
                literal += body[i + 1:i + 3]
                i += 3
                continue
            if body.startswith("%{", i):
                return Unknown("template directive (%{...})")
            if body.startswith("${", i):
                end = _scan_braces(body, i + 1)
                if literal:
                    parts.append(_unescape(literal) if escaped else literal)
                    literal = ""
                parts.append(self.expr(body[i + 2:end - 1]))
                i = end
                continue
            if escaped and body[i] == "\\" and i + 1 < len(body):
                literal += body[i:i + 2]
                i += 2
                continue
            literal += body[i]
            i += 1
        if literal:
            parts.append(_unescape(literal) if escaped else literal)
        if len(parts) == 1 and not isinstance(parts[0], str):
            return parts[0]  # "${var.x}" keeps the variable's type
        for part in parts:
            if is_unknown(part):
                return part
        return "".join(_to_str(p) for p in parts)

    # References -------------------------------------------------------------

    def finish(self, value: Any) -> Any:
        if isinstance(value, _ResourceRef):
            return Unknown(f"{value.tf_type}.{value.name} is only known after apply")
        return value

    def root(self, name: str, parser: _Parser) -> Any:
        if name == "var":
            attr = parser.attr()
            if attr not in self.module.variables:
                return Unknown(f"variable {attr} is not declared")
            return self.module.variables[attr]
        if name == "local":
            return self.module.local(parser.attr())
        if name == "count":
            parser.attr()
            return Unknown("count.index outside count") if self.count_index is None else self.count_index
        if name == "each":
            attr = parser.attr()
            if self.each is None:
                return Unknown("each outside for_each")
            return self.each[0] if attr == "key" else self.each[1]
        if name == "path":
            attr = parser.attr()
            return str(self.module.directory) if attr == "module" else Unknown(f"path.{attr}")
        if name == "data":
            parts = [parser.attr(), parser.attr()]
            return Unknown(f"data.{'.'.join(parts)} is read at plan time")
        if name == "module":
            return Unknown(f"output of module {parser.attr()}")
        if name in ("self", "terraform"):
            return Unknown(name)
        if "_" in name and parser.peek() == ("op", "."):
            return _ResourceRef(name, parser.attr())
        return Unknown(f"reference {name}")

    def attribute(self, value: Any, attr: str) -> Any:
        if isinstance(value, _ResourceRef):
            if value.tf_type == "azurerm_resource_group" and attr == "location":
                return self.module.resource_group_location(value.name, value.index)
            return Unknown(f"{value.tf_type}.{value.name}.{attr} is only known after apply")
        if is_unknown(value):
            return value
        if isinstance(value, dict):
            if attr in value:
                return value[attr]
            raise _EvalError(f"no attribute {attr}")
        raise _EvalError(f"attribute {attr} of {type(value).__name__}")

    def index(self, value: Any, key: Any) -> Any:
        if isinstance(value, _ResourceRef):
            return _ResourceRef(value.tf_type, value.name, key)
        if is_unknown(value):
            return value
        if is_unknown(key):
            return key
        if isinstance(value, dict):
            key = _to_str(key)
            if key in value:
                return value[key]
            raise _EvalError(f"no key {key}")
        if isinstance(value, list) and isinstance(key, (int, float)) and not isinstance(key, bool):
            return value[int(key)]
        raise _EvalError("invalid index")


class _Parser:
    """Recursive-descent parser for HCL expressions that evaluates as it goes."""

    def __init__(self, tokens: list[tuple[str, Any]], scope: _Scope):
        self.tokens, self.pos, self.scope = tokens, 0, scope

    def peek(self, offset: int = 0) -> tuple[str, Any]:
        return self.tokens[min(self.pos + offset, len(self.tokens) - 1)]

    def take(self) -> tuple[str, Any]:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def expect(self, op: str) -> None:
        if self.take() != ("op", op):
            raise _EvalError(f"expected {op!r}")

    def attr(self) -> str:
        self.expect(".")
        kind, value = self.take()
        if kind != "ident":
            raise _EvalError("expected an attribute name")
        return value

    # Precedence climbing ------------------------------------------------------

    def expression(self) -> Any:
        cond = self.binary(0)
        if self.peek() == ("op", "?"):
            self.take()
            yes = self.expression()
            self.expect(":")
            no = self.expression()
            cond, yes, no = (self.scope.finish(v) for v in (cond, yes, no))
            if is_unknown(cond):
                return cond
            if not isinstance(cond, bool):
                raise _EvalError("condition is not a bool")
            return yes if cond else no
        return cond

    _LEVELS = (("||",), ("&&",), ("==", "!="), ("<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%"))

    def binary(self, level: int) -> Any:
        if level == len(self._LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek()[0] == "op" and self.peek()[1] in self._LEVELS[level]:
            op = self.take()[1]
            right = self.binary(level + 1)
            left = _binary(op, self.scope.finish(left), self.scope.finish(right))
        return left

    def unary(self) -> Any:
        if self.peek() in (("op", "!"), ("op", "-")):
            op = self.take()[1]
            value = self.scope.finish(self.unary())
            if is_unknown(value):
                return value
            if op == "!":
                if not isinstance(value, bool):
                    raise _EvalError("! on a non-bool")
                return not value
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise _EvalError("- on a non-number")
            return -value
        return self.postfix(self.primary())

    def postfix(self, value: Any) -> Any:
        while True:
            token = self.peek()
            if token == ("op", ".") and self.peek(1)[0] == "ident":
                value = self.scope.attribute(value, self.attr())
            elif token == ("op", ".") and self.peek(1) == ("num", self.peek(1)[1]):
                self.take()
                value = self.scope.index(value, int(self.take()[1]))
            elif token == ("op", "[") and self.peek(1) == ("op", "*"):
                self._skip_group("[", "]")
                value = Unknown("splat expression")
            elif token == ("op", ".") and self.peek(1) == ("op", "*"):
                self.take()
                self.take()
                value = Unknown("splat expression")
            elif token == ("op", "["):
                self.take()
                key = self.scope.finish(self.expression())
                self.expect("]")
                value = self.scope.index(value, key)
            else:
                return value

    def primary(self) -> Any:
        kind, value = self.take()
        if kind == "num":
            number = float(value)
            return int(number) if number.is_integer() and "." not in value and "e" not in value.lower() else number
        if kind == "str":
            return self.scope.template(value, escaped=True)
        if kind == "ident":
            if value in ("true", "false"):
                return value == "true"
            if value == "null":
                return None
            if self.peek() == ("op", "("):
                return self.call(value)
            return self.scope.root(value, self)
        if (kind, value) == ("op", "("):
            inner = self.expression()
            self.expect(")")
            return inner
        if (kind, value) == ("op", "["):
            if self.peek() == ("ident", "for"):
                self.pos -= 1
                self._skip_group("[", "]")
                return Unknown("for expression")
            items = []
            while self.peek() != ("op", "]"):
                items.append(self.scope.finish(self.expression()))
                if self.peek() == ("op", ","):
                    self.take()
            self.take()
            return items
        if (kind, value) == ("op", "{"):
            if self.peek() == ("ident", "for"):
                self.pos -= 1
                self._skip_group("{", "}")
                return Unknown("for expression")
            obj: dict[str, Any] = {}
            unknown_key = None
            while self.peek() != ("op", "}"):
                if self.peek()[0] == "ident" and self.peek(1) in (("op", "="), ("op", ":")):
                    key: Any = self.take()[1]
                else:
                    key = self.scope.finish(self.expression())
                if self.take() not in (("op", "="), ("op", ":")):
                    raise _EvalError("expected = in object")
                item = self.scope.finish(self.expression())
                if is_unknown(key):
                    unknown_key = key
                else:
                    obj[_to_str(key)] = item
                if self.peek() == ("op", ","):
                    self.take()
            self.take()
            return unknown_key if unknown_key is not None else obj
        raise _EvalError(f"unexpected {value!r}")

    def _skip_group(self, open_: str, close: str) -> None:
        depth = 0
        while True:
            token = self.take()
            if token[0] == "end":
                raise _EvalError(f"unclosed {open_}")
            if token == ("op", open_):
                depth += 1
            elif token == ("op", close):
                depth -= 1
                if depth == 0:
                    return

    def call(self, name: str) -> Any:
        self.expect("(")
        args = []
        expand = False
        while self.peek() != ("op", ")"):
            args.append(self.scope.finish(self.expression()))
            if self.peek() == ("op", "..."):
                self.take()
                expand = True
            if self.peek() == ("op", ","):
                self.take()
        self.take()
        if expand:
            if is_unknown(args[-1]):
                return args[-1]
            if not isinstance(args[-1], list):
                raise _EvalError("... needs a list")
            args = args[:-1] + args[-1]
        fn = _FUNCTIONS.get(name)
        if fn is None:
            return Unknown(f"function {name}() is not evaluated statically")
        if name != "coalesce":
            for arg in args:
                if _has_unknown(arg):
                    return arg if is_unknown(arg) else Unknown(f"{name}() of an unknown value")
        try:
            return fn(*args)
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise _EvalError(f"{name}(): {exc}") from exc


def _has_unknown(value: Any) -> bool:
    if is_unknown(value):
        return True
    if isinstance(value, dict):
        return any(_has_unknown(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_unknown(v) for v in value)
    return False


def _number(value: Any) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                return float(value)
        raise _EvalError("not a number")
    return value


def _binary(op: str, left: Any, right: Any) -> Any:
    if op == "&&":
        if left is False or right is False:
            return False
    if op == "||":
        if left is True or right is True:
            return True
    if is_unknown(left):
        return left
    if is_unknown(right):
        return right
    if op in ("&&", "||"):
        if not isinstance(left, bool) or not isinstance(right, bool):
            raise _EvalError(f"{op} on non-bools")
        return (left and right) if op == "&&" else (left or right)
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    a, b = _number(left), _number(right)
    if op == "<":
        return a < b
    if op == ">":
        return a > b
    if op == "<=":
        return a <= b
    if op == ">=":
        return a >= b
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        result = a / b
        return int(result) if result.is_integer() else result
    if op == "%":
        return a % b
    raise _EvalError(f"operator {op}")


def _lookup(mapping: dict, key: Any, *default: Any) -> Any:
    key = _to_str(key)
    if key in mapping:
        return mapping[key]
    if default:
        return default[0]
    raise KeyError(key)


def _merge(*maps: dict) -> dict:
    out: dict = {}
    for m in maps:
        if m is None:
            continue
        if not isinstance(m, dict):
            raise TypeError("merge() takes maps")
        out.update(m)
    return out


def _coalesce(*values: Any) -> Any:
    for value in values:
        if is_unknown(value):
            return value
        if value is not None and value != "":
            return value
    raise ValueError("no non-null argument")


def _toset(values: list) -> list:
    out: list = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _tobool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value in ("true", "false"):
        return value == "true"
    raise ValueError("not a bool")


_FUNCTIONS: dict[str, Any] = {
    "lookup": _lookup,
    "merge": _merge,
    "coalesce": _coalesce,
    "concat": lambda *lists: [x for lst in lists for x in lst],
    "length": len,
    "lower": lambda s: str(s).lower(),
    "upper": lambda s: str(s).upper(),
    "tostring": _to_str,
    "tonumber": _number,
    "tobool": _tobool,
    "toset": _toset,
    "tolist": list,
    "tomap": dict,
    "keys": lambda m: sorted(m),
    "values": lambda m: [m[k] for k in sorted(m)],
    "contains": lambda lst, v: v in lst,
    "join": lambda sep, lst: sep.join(_to_str(x) for x in lst),
    "max": lambda *xs: max(_number(x) for x in xs),
    "min": lambda *xs: min(_number(x) for x in xs),
}


# ── Configuration directories ────────────────────────────────────────────

class _Module:
    def __init__(self, directory: Path, prefix: str, inputs: dict[str, Any], notes: list[str], depth: int,
                 tfvars: Path | None = None, root: bool = False):
        self.directory, self.prefix, self.notes, self.depth = directory, prefix, notes, depth
        files = sorted(p for p in directory.glob("*.tf") if not _is_override(p))
        skipped = sorted(p.name for p in directory.glob("*.tf") if _is_override(p))
        if skipped:
            notes.append(f"{prefix or 'root'}: override files not merged: {', '.join(skipped)}")
        self.parsed = [(path, _parse_file(path)) for path in files]
        self.locals_raw: dict[str, Any] = {}
        self.locals_cache: dict[str, Any] = {}
        self.locals_busy: set[str] = set()
        self.resource_bodies: dict[tuple[str, str], dict] = {}
        empty = _Scope(self)
        self.variables: dict[str, Any] = {}
        declared: dict[str, dict] = {}
        for _, parsed in self.parsed:
            for block in _blocks(parsed, "variable"):
                for name, body in block.items():
                    declared[_key(name)] = body if isinstance(body, dict) else {}
            for block in _blocks(parsed, "locals"):
                for name, raw in block.items():
                    if not str(name).startswith("__"):
                        self.locals_raw[_key(name)] = raw
            for block in _blocks(parsed, "resource"):
                for rtype, named in block.items():
                    for name, body in (named or {}).items():
                        self.resource_bodies[(_key(rtype), _key(name))] = body if isinstance(body, dict) else {}
        supplied: dict[str, Any] = {}
        if root:
            for auto in _auto_tfvars(directory):
                supplied.update(_read_tfvars(auto, empty))
            if tfvars is not None:
                supplied.update(_read_tfvars(tfvars, empty))
        supplied.update(inputs)
        for name, body in declared.items():
            if name in supplied:
                self.variables[name] = supplied[name]
            elif "default" in body:
                self.variables[name] = empty.value(body["default"])
            else:
                self.variables[name] = Unknown(f"variable {name} has no value")

    def local(self, name: str) -> Any:
        if name in self.locals_cache:
            return self.locals_cache[name]
        if name not in self.locals_raw:
            return Unknown(f"local.{name} is not declared")
        if name in self.locals_busy:
            return Unknown(f"local.{name} refers to itself")
        self.locals_busy.add(name)
        try:
            value = _Scope(self).value(self.locals_raw[name])
        finally:
            self.locals_busy.discard(name)
        self.locals_cache[name] = value
        return value

    def resource_group_location(self, name: str, index: Any) -> Any:
        body = self.resource_bodies.get(("azurerm_resource_group", name))
        if body is None:
            return Unknown(f"azurerm_resource_group.{name} is not declared in this module")
        each = None
        if "for_each" in body and index is not None:
            collection = _Scope(self).value(body["for_each"])
            if isinstance(collection, dict) and _to_str(index) in collection:
                each = (_to_str(index), collection[_to_str(index)])
            elif isinstance(collection, list):
                each = (index, index)
        scope = _Scope(self, count_index=index if "count" in body else None, each=each)
        return scope.value(body.get("location"))


def _is_override(path: Path) -> bool:
    return path.name == "override.tf" or path.name.endswith("_override.tf")


def _auto_tfvars(directory: Path) -> list[Path]:
    """Files Terraform loads on its own, in Terraform's order."""
    found = [directory / "terraform.tfvars", directory / "terraform.tfvars.json"]
    found += sorted(directory.glob("*.auto.tfvars")) + sorted(directory.glob("*.auto.tfvars.json"))
    return [p for p in found if p.is_file()]


def _read_tfvars(path: Path, scope: _Scope) -> dict[str, Any]:
    if path.name.endswith(".json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ResolveError(f"Could not parse {path.name}: {exc}") from exc
        return dict(data) if isinstance(data, dict) else {}
    parsed = _parse_file(path)
    return {_key(k): scope.value(v) for k, v in parsed.items() if not str(k).startswith("__")}


# ── Expansion into Resources ─────────────────────────────────────────────

class _Tracked(dict):
    """A dict that records which Unknown values the mapper reads."""

    def __init__(self, data: dict, seen: list):
        super().__init__({k: _track(v, seen) for k, v in data.items()})
        self._seen = seen

    def get(self, key, default=None):
        value = super().get(key, default)
        if is_unknown(value):
            self._seen.append(value)
        return value

    def __getitem__(self, key):
        value = super().__getitem__(key)
        if is_unknown(value):
            self._seen.append(value)
        return value


def _track(value: Any, seen: list) -> Any:
    if isinstance(value, dict):
        return _Tracked(value, seen)
    if isinstance(value, list):
        return [_track(v, seen) for v in value]
    return value


def _unknowns_in(value: Any, out: list) -> list:
    if is_unknown(value):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _unknowns_in(v, out)
    elif isinstance(value, list):
        for v in value:
            _unknowns_in(v, out)
    return out


def _strip_unknown(value: Any) -> Any:
    if is_unknown(value):
        return None
    if isinstance(value, dict):
        return {k: _strip_unknown(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_unknown(v) for v in value]
    return value


def _map(tf_type: str, attrs: dict) -> tuple[str, dict, str, dict]:
    """Run the shared mapper; if it would turn an Unknown into a concrete value, fail closed."""
    seen: list = []
    reason = None
    try:
        mapped = _tf_to_arm(tf_type, _Tracked(attrs, seen))
    except (TypeError, ValueError, AttributeError) as exc:
        mapped = None
        reason = seen[0].reason if seen else f"an attribute has an unexpected value ({exc})"
    if mapped is None and reason is None:
        return f"terraform/{tf_type}", {}, "", {}
    if reason is None:
        kept = {id(u) for u in _unknowns_in(list(mapped), [])}
        lost = [u for u in seen if id(u) not in kept]
        if not lost:
            rtype, sku, kind, props = mapped
            return rtype, _plain(sku), kind if isinstance(kind, str) else "", _plain(props)
        reason = lost[0].reason
    try:
        fallback = _tf_to_arm(tf_type, _strip_unknown(attrs))
    except (TypeError, ValueError, AttributeError):
        fallback = None
    rtype = fallback[0] if fallback else f"terraform/{tf_type}"
    return rtype, {}, "", {"_unresolved": Unknown(f"depends on a value known only at apply time: {reason}")}


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in dict.items(value)}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _expansions(body: dict, scope: _Scope, label: str, notes: list[str]) -> list[tuple[str, Any, Any]]:
    """(address suffix, count.index, each) for every instance of a resource or module block."""
    if "count" in body:
        count = scope.value(body["count"])
        if is_unknown(count) or isinstance(count, bool) or not isinstance(count, (int, float)):
            notes.append(f"{label}: count unknown, counted once as conditional")
            return [("", Unknown(f"{label} count"), None)]
        return [(f"[{i}]", i, None) for i in range(int(count))]
    if "for_each" in body:
        collection = scope.value(body["for_each"])
        if isinstance(collection, dict) and not any(is_unknown(k) for k in collection):
            return [(f'["{k}"]', None, (k, v)) for k, v in collection.items()]
        if isinstance(collection, list) and all(isinstance(v, str) for v in collection):
            return [(f'["{v}"]', None, (v, v)) for v in _toset(collection)]
        notes.append(f"{label}: for_each unknown, counted once as conditional")
        return [("", None, (Unknown(f"{label} for_each key"), Unknown(f"{label} for_each value")))]
    return [("", None, None)]


def _walk(module: _Module, region: str, out: list[Resource]) -> None:
    for path, parsed in module.parsed:
        for block in _blocks(parsed, "resource"):
            for rtype, named in block.items():
                tf_type = _key(rtype)
                if not tf_type.startswith("azurerm_"):
                    continue
                for name, body in (named or {}).items():
                    body = body if isinstance(body, dict) else {}
                    base = f"{module.prefix}{tf_type}.{_key(name)}"
                    for suffix, index, each in _expansions(body, _Scope(module), base, module.notes):
                        conditional = is_unknown(index) or (each is not None and is_unknown(each[0]))
                        scope = _Scope(module, index, each)
                        attrs = {_key(k): scope.value(v) for k, v in body.items()
                                 if _key(k) not in _META_ARGS and not str(k).startswith("__")}
                        out.append(_resource(tf_type, base + suffix, attrs, region, conditional, path,
                                             module.notes))
        for block in _blocks(parsed, "module"):
            for name, body in block.items():
                _walk_module(module, _key(name), body if isinstance(body, dict) else {}, region, out)


def _walk_module(parent: _Module, name: str, body: dict, region: str, out: list[Resource]) -> None:
    label = f"{parent.prefix}module.{name}"
    source = _Scope(parent).value(body.get("source"))
    if not isinstance(source, str) or not source.startswith(("./", "../")):
        parent.notes.append(f"{label}: module source {source if isinstance(source, str) else '(unknown)'} "
                            "is not local, so its resources are not priced")
        return
    directory = (parent.directory / source).resolve()
    if not directory.is_dir() or not any(directory.glob("*.tf")):
        parent.notes.append(f"{label}: module directory {source} not found")
        return
    if parent.depth >= _MAX_MODULE_DEPTH:
        parent.notes.append(f"{label}: module nesting too deep, not expanded")
        return
    for suffix, index, each in _expansions(body, _Scope(parent), label, parent.notes):
        scope = _Scope(parent, index, each)
        inputs = {_key(k): scope.value(v) for k, v in body.items()
                  if _key(k) not in _MODULE_META and not str(k).startswith("__")}
        child = _Module(directory, f"{label}{suffix}.", inputs, parent.notes, parent.depth + 1)
        before = len(out)
        _walk(child, region, out)
        if is_unknown(index) or (each is not None and is_unknown(each[0])):
            for r in out[before:]:
                r.conditional_unknown = True


def _resource(tf_type: str, address: str, attrs: dict, region: str, conditional: bool, path: Path,
              notes: list[str]) -> Resource:
    rtype, sku, kind, props = _map(tf_type, attrs)
    if "_unresolved" in props:
        notes.append(f"{address}: {props['_unresolved'].reason}")
    location = attrs.get("location")
    if isinstance(location, str) and location:
        location = normalize_region(location)
    else:
        if is_unknown(location) and rtype not in ("microsoft.resources/tags",):
            notes.append(f"{address}: location unknown ({location.reason}), priced in {region}")
        location = region
    name = attrs.get("name")
    tags = attrs.get("tags") if "tags" in attrs else None
    return Resource(address=address, type=rtype, name=name if isinstance(name, str) else address,
                    module=".".join(address.split(".")[:2]) if address.startswith("module.") else address,
                    location=location, sku=sku, kind=kind, properties=props, conditional_unknown=conditional,
                    tags=tags if isinstance(tags, dict) or is_unknown(tags) else None,
                    source="terraform", file=str(path))


def resolve_hcl(directory: Path, tfvars: Path | None = None,
                region: str = "eastus2") -> tuple[list[Resource], list[str]]:
    """Return the azurerm resources a Terraform configuration declares, with notes on what was not seen."""
    directory = Path(directory)
    if directory.is_file():
        directory = directory.parent
    if not directory.is_dir() or not any(directory.glob("*.tf")):
        raise ResolveError(f"No Terraform (*.tf) files in {directory}")
    notes: list[str] = []
    root = _Module(directory, "", {}, notes, 0, tfvars=tfvars, root=True)
    resources: list[Resource] = []
    _walk(root, normalize_region(region) or "eastus2", resources)
    notes.insert(0, "Terraform read from HCL source without a plan: values known only after apply, "
                    "data sources and remote modules are not seen")
    return resources, notes
