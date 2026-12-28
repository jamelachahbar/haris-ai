"""A small, offline ARM template expression evaluator.

It evaluates the subset of the ARM expression language that Bicep and Azure
Verified Modules emit, so Preflight can see through parameters, conditions,
copy loops and nested deployments without Azure credentials.

Anything that only exists at deployment time (``reference()``, ``list*()``,
``utcNow()`` and similar) evaluates to :class:`Unknown`. Unknown values
propagate through strict functions instead of being guessed, which keeps the
"unknown is never zero" rule honest further down the pipeline.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

SUBSCRIPTION_ID = "00000000-0000-0000-0000-000000000000"
RESOURCE_GROUP = "preflight-rg"
TENANT_ID = "00000000-0000-0000-0000-000000000001"


class ArmEvalError(Exception):
    """Raised for malformed expressions; callers turn it into Unknown."""


@dataclass(frozen=True)
class Unknown:
    """A value that cannot be known before deployment."""

    reason: str = "unknown"

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Unknown({self.reason!r})"


def is_unknown(value: Any) -> bool:
    return isinstance(value, Unknown)


def contains_unknown(value: Any) -> bool:
    if isinstance(value, Unknown):
        return True
    if isinstance(value, dict):
        return any(contains_unknown(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_unknown(v) for v in value)
    return False


# ── Parsing ──────────────────────────────────────────────────────────────

_TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>-?\d+(?:\.\d+)?)|(?P<id>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)|(?P<op>[()\[\],.]))"
)


@dataclass
class Lit:
    value: Any


@dataclass
class Call:
    name: str
    args: list


@dataclass
class Prop:
    target: Any
    key: Any  # str for .name, node for [expr]


def _tokenize(text: str) -> list[tuple[str, str]]:
    tokens, pos = [], 0
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        match = _TOKEN.match(text, pos)
        if not match or match.end() == pos:
            raise ArmEvalError(f"Cannot parse expression near {text[pos:pos + 20]!r}")
        kind = match.lastgroup
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.tokens = _tokenize(text)
        self.i = 0

    def peek(self, value: str | None = None):
        if self.i >= len(self.tokens):
            return None
        tok = self.tokens[self.i]
        if value is not None and tok[1] != value:
            return None
        return tok

    def take(self, value: str | None = None):
        tok = self.peek(value)
        if tok is None:
            raise ArmEvalError(f"Expected {value or 'token'}")
        self.i += 1
        return tok

    def parse(self):
        node = self.expr()
        if self.i != len(self.tokens):
            raise ArmEvalError("Trailing tokens in expression")
        return node

    def expr(self):
        kind, value = self.take()
        if kind == "str":
            node = Lit(value[1:-1].replace("''", "'"))
        elif kind == "num":
            node = Lit(float(value) if "." in value else int(value))
        elif kind == "id":
            if self.peek("("):
                self.take("(")
                args = []
                if not self.peek(")"):
                    while True:
                        args.append(self.expr())
                        if self.peek(","):
                            self.take(",")
                            continue
                        break
                self.take(")")
                node = Call(value, args)
            elif value.lower() in ("true", "false", "null"):
                node = Lit({"true": True, "false": False, "null": None}[value.lower()])
            else:
                raise ArmEvalError(f"Bare identifier {value!r}")
        else:
            raise ArmEvalError(f"Unexpected token {value!r}")
        while True:
            if self.peek("."):
                self.take(".")
                _, name = self.take()
                # "a.b.c" can arrive as one id token after a dot
                for part in name.split("."):
                    node = Prop(node, part)
            elif self.peek("["):
                self.take("[")
                key = self.expr()
                self.take("]")
                node = Prop(node, key)
            else:
                return node


_PARSE_CACHE: dict[str, Any] = {}


def parse(text: str):
    node = _PARSE_CACHE.get(text)
    if node is None:
        node = _Parser(text).parse()
        _PARSE_CACHE[text] = node
    return node


def is_expression(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("[") and value.endswith("]") and not value.startswith("[[")


# ── Helpers ──────────────────────────────────────────────────────────────

def get_ci(obj: dict, key: str, default: Any = None) -> Any:
    if key in obj:
        return obj[key]
    lowered = key.lower()
    for k, v in obj.items():
        if isinstance(k, str) and k.lower() == lowered:
            return v
    return default


def _arm_string(value: Any) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _equals(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    return a == b


def unique_string(*parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode()).digest()
    return base64.b32encode(digest).decode().lower().rstrip("=")[:13]


# ── Evaluation context ───────────────────────────────────────────────────

@dataclass
class Context:
    parameters: dict[str, Any] = field(default_factory=dict)
    variable_defs: dict[str, Any] = field(default_factory=dict)
    functions: dict[str, dict] = field(default_factory=dict)
    region: str = "eastus2"
    deployment_name: str = "preflight"
    copy_index: dict[str | None, int] = field(default_factory=dict)
    lambda_vars: dict[str, Any] = field(default_factory=dict)
    _variables: dict[str, Any] = field(default_factory=dict)
    _resolving: set = field(default_factory=set)

    def child(self, **changes) -> Context:
        ctx = Context(
            parameters=self.parameters, variable_defs=self.variable_defs, functions=self.functions,
            region=self.region, deployment_name=self.deployment_name,
            copy_index=dict(self.copy_index), lambda_vars=dict(self.lambda_vars),
        )
        ctx._variables = self._variables
        ctx._resolving = self._resolving
        for key, value in changes.items():
            setattr(ctx, key, value)
        return ctx

    def variable(self, name: str) -> Any:
        key = name.lower()
        for k in self._variables:
            if k == key:
                return self._variables[k]
        definition = None
        found = False
        for k, v in self.variable_defs.items():
            if k.lower() == key:
                definition, found = v, True
                break
        if not found:
            # copy-generated variables live under "copy"
            for item in self.variable_defs.get("copy", []) or []:
                if isinstance(item, dict) and str(item.get("name", "")).lower() == key:
                    definition, found = {"__copy__": item}, True
                    break
        if not found:
            return Unknown(f"variable {name} not defined")
        if key in self._resolving:
            return Unknown(f"circular variable {name}")
        self._resolving.add(key)
        try:
            if isinstance(definition, dict) and "__copy__" in definition:
                value = self._eval_copy_variable(definition["__copy__"])
            else:
                value = evaluate(definition, self.child(copy_index={}))
        finally:
            self._resolving.discard(key)
        self._variables[key] = value
        return value

    def _eval_copy_variable(self, item: dict) -> Any:
        count = evaluate(item.get("count"), self)
        if is_unknown(count):
            return Unknown(f"copy count for {item.get('name')} unknown")
        out = []
        for i in range(int(count)):
            out.append(evaluate(item.get("input"), self.child(copy_index={**self.copy_index, item.get("name"): i})))
        return out

    def parameter(self, name: str) -> Any:
        value = get_ci(self.parameters, name, _MISSING)
        if value is _MISSING:
            return Unknown(f"parameter {name} not supplied")
        return value


_MISSING = object()


def evaluate(value: Any, ctx: Context) -> Any:
    """Evaluate a template value (string, object or array) deeply."""
    if isinstance(value, str):
        if value.startswith("[["):
            return value[1:]
        if is_expression(value):
            try:
                return _eval(parse(value[1:-1]), ctx)
            except ArmEvalError as exc:
                return Unknown(str(exc))
            except (TypeError, ValueError, KeyError, IndexError, ZeroDivisionError, AttributeError) as exc:
                return Unknown(f"evaluation failed: {exc}")
        return value
    if isinstance(value, dict):
        return {evaluate(k, ctx) if isinstance(k, str) and is_expression(k) else k: evaluate(v, ctx)
                for k, v in value.items()}
    if isinstance(value, list):
        return [evaluate(v, ctx) for v in value]
    return value


def _eval(node: Any, ctx: Context) -> Any:
    if isinstance(node, Lit):
        return node.value
    if isinstance(node, Prop):
        target = _eval(node.target, ctx)
        key = node.key if isinstance(node.key, str) else _eval(node.key, ctx)
        if is_unknown(target):
            return target
        if is_unknown(key):
            return key
        if isinstance(target, dict):
            value = get_ci(target, str(key), _MISSING)
            if value is _MISSING:
                raise ArmEvalError(f"Property {key!r} not found")
            return value
        if isinstance(target, list):
            return target[int(key)]
        if isinstance(target, str) and isinstance(key, int):
            return target[key]
        raise ArmEvalError(f"Cannot access {key!r} on {type(target).__name__}")
    if isinstance(node, Call):
        return _call(node, ctx)
    raise ArmEvalError("Unknown node")


# Functions whose arguments are evaluated lazily.
def _fn_if(node, ctx):
    cond = _eval(node.args[0], ctx)
    if is_unknown(cond):
        a, b = _eval(node.args[1], ctx), _eval(node.args[2], ctx)
        return a if a == b else Unknown("condition unknown")
    return _eval(node.args[1] if cond else node.args[2], ctx)


def _fn_coalesce(node, ctx):
    for arg in node.args:
        value = _eval(arg, ctx)
        if is_unknown(value):
            return value
        if value is not None:
            return value
    return None


def _fn_and(node, ctx):
    unknown = None
    for arg in node.args:
        value = _eval(arg, ctx)
        if is_unknown(value):
            unknown = value
        elif not value:
            return False
    return unknown if unknown is not None else True


def _fn_or(node, ctx):
    unknown = None
    for arg in node.args:
        value = _eval(arg, ctx)
        if is_unknown(value):
            unknown = value
        elif value:
            return True
    return unknown if unknown is not None else False


@dataclass
class _Lambda:
    names: list
    body: Any
    ctx: Context

    def __call__(self, *values):
        return _eval(self.body, self.ctx.child(lambda_vars={**self.ctx.lambda_vars, **dict(zip(self.names, values, strict=False))}))


def _fn_lambda(node, ctx):
    names = [_eval(a, ctx) for a in node.args[:-1]]
    return _Lambda(names, node.args[-1], ctx)


def _fn_tryget(node, ctx):
    value = _eval(node.args[0], ctx)
    for arg in node.args[1:]:
        if is_unknown(value):
            return value
        key = _eval(arg, ctx)
        if is_unknown(key):
            return key
        if isinstance(value, dict):
            value = get_ci(value, str(key), None)
        elif isinstance(value, list) and isinstance(key, int) and -len(value) <= key < len(value):
            value = value[key]
        else:
            return None
        if value is None:
            return None
    return value


_LAZY = {"if": _fn_if, "coalesce": _fn_coalesce, "and": _fn_and, "or": _fn_or,
         "lambda": _fn_lambda, "tryget": _fn_tryget}

# Constructors keep Unknown values inside containers instead of poisoning.
_TOLERANT = {"createobject", "createarray", "union", "array", "json", "items", "shallowmerge",
             "empty", "length", "contains", "objectkeys", "parameters", "variables", "equals", "not",
             "concat", "filter", "map", "reduce", "sort", "toobject", "first", "last", "take", "skip",
             "flatten", "mapvalues", "groupby", "intersection"}


def _call(node: Call, ctx: Context) -> Any:
    name = node.name.lower()
    if name in _LAZY:
        return _LAZY[name](node, ctx)
    if "." in name and name.split(".")[0] in ("sys", "az"):
        name = name.split(".", 1)[1]
    elif "." in name:
        return _call_user_function(node, ctx)
    args = [_eval(arg, ctx) for arg in node.args]
    if name not in _TOLERANT:
        for arg in args:
            if is_unknown(arg):
                return arg
    fn = _FUNCTIONS.get(name)
    if fn is None:
        if name.startswith("list") or name in _RUNTIME:
            return Unknown(f"{node.name}() is only known at deployment time")
        return Unknown(f"function {node.name}() is not supported by Preflight")
    return fn(ctx, *args)


def _call_user_function(node: Call, ctx: Context) -> Any:
    namespace, member = node.name.split(".", 1)
    ns = get_ci(ctx.functions, namespace)
    definition = get_ci(ns or {}, member)
    if not isinstance(definition, dict):
        return Unknown(f"user function {node.name} not found")
    args = [_eval(a, ctx) for a in node.args]
    params = {p.get("name"): v for p, v in zip(definition.get("parameters", []), args, strict=False)}
    fn_ctx = Context(parameters=params, functions=ctx.functions, region=ctx.region)
    return evaluate((definition.get("output") or {}).get("value"), fn_ctx)


_RUNTIME = {"reference", "utcnow", "newguid", "deployer", "pickzones", "datetimeadd", "datetimefromepoch",
            "datetimetoepoch", "getsecret", "references"}


def _resource_id(ctx, *args):
    args = [str(a) for a in args]
    sub, rg = SUBSCRIPTION_ID, RESOURCE_GROUP
    type_index = next((i for i, a in enumerate(args) if "/" in a and "." in a.split("/")[0]), None)
    if type_index is None:
        raise ArmEvalError("resourceId() without a resource type")
    prefix = args[:type_index]
    if len(prefix) == 2:
        sub, rg = prefix
    elif len(prefix) == 1:
        rg = prefix[0]
    rtype, names = args[type_index], args[type_index + 1:]
    segments = rtype.split("/")
    path = segments[0]
    for seg, n in zip(segments[1:], names, strict=False):
        path += f"/{seg}/{n}"
    return f"/subscriptions/{sub}/resourceGroups/{rg}/providers/{path}"


def _format(ctx, fmt, *args):
    def repl(match):
        index = int(match.group(1))
        return _arm_string(args[index])
    return re.sub(r"\{(\d+)(?::[^}]*)?\}", repl, str(fmt))


def _union(ctx, *args):
    if args and all(isinstance(a, dict) for a in args):
        out: dict = {}
        for a in args:
            for k, v in a.items():
                if isinstance(v, dict) and isinstance(out.get(k), dict):
                    out[k] = _union(ctx, out[k], v)
                else:
                    out[k] = v
        return out
    if any(is_unknown(a) for a in args):
        return next(a for a in args if is_unknown(a))
    out = []
    for a in args:
        for v in a:
            if v not in out:
                out.append(v)
    return out


def _concat(ctx, *args):
    if any(is_unknown(a) for a in args):
        return next(a for a in args if is_unknown(a))
    if args and isinstance(args[0], list):
        out = []
        for a in args:
            out.extend(a if isinstance(a, list) else [a])
        return out
    return "".join(_arm_string(a) for a in args)


def _contains(ctx, container, item):
    if is_unknown(container) or is_unknown(item):
        return Unknown("contains() on unknown value")
    if isinstance(container, dict):
        return get_ci(container, str(item), _MISSING) is not _MISSING
    if isinstance(container, str):
        return str(item).lower() in container.lower()
    return any(_equals(v, item) for v in container)


def _empty(ctx, value):
    if is_unknown(value):
        return value
    return value is None or (hasattr(value, "__len__") and len(value) == 0)


def _length(ctx, value):
    if is_unknown(value):
        return value
    return len(value)


def _equals_fn(ctx, a, b):
    if is_unknown(a) or is_unknown(b):
        return Unknown("equals() on unknown value")
    return _equals(a, b)


def _not(ctx, value):
    if is_unknown(value):
        return value
    return not value


def _first(ctx, value):
    if is_unknown(value):
        return value
    return value[0] if value else None


def _last(ctx, value):
    if is_unknown(value):
        return value
    return value[-1] if value else None


def _take(ctx, value, n):
    if is_unknown(value) or is_unknown(n):
        return Unknown("take() on unknown value")
    return value[: max(0, int(n))]


def _skip(ctx, value, n):
    if is_unknown(value) or is_unknown(n):
        return Unknown("skip() on unknown value")
    return value[max(0, int(n)):]


def _items(ctx, obj):
    if is_unknown(obj):
        return obj
    return [{"key": k, "value": v} for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]).lower())]


def _object_keys(ctx, obj):
    if is_unknown(obj):
        return obj
    return list(obj.keys())


def _lambda_apply(kind):
    def run(ctx, seq, fn, *rest):
        if is_unknown(seq):
            return seq
        if kind == "filter":
            return [v for v in seq if fn(v) is True]
        if kind == "map":
            return [fn(v) for v in seq]
        if kind == "sort":
            items = list(seq)
            # stable insertion sort using lambda(a, b) -> a < b
            out: list = []
            for v in items:
                pos = len(out)
                for i, w in enumerate(out):
                    if fn(v, w) is True:
                        pos = i
                        break
                out.insert(pos, v)
            return out
        if kind == "toobject":
            value_fn = rest[0] if rest else (lambda v: v)
            return {fn(v): value_fn(v) for v in seq}
        if kind == "mapvalues":
            return {k: fn(v) for k, v in seq.items()}
        if kind == "groupby":
            out: dict = {}
            for v in seq:
                out.setdefault(fn(v), []).append(v)
            return out
        raise ArmEvalError(kind)
    return run


def _reduce(ctx, seq, initial, fn):
    if is_unknown(seq):
        return seq
    acc = initial
    for v in seq:
        acc = fn(acc, v)
    return acc


def _flatten(ctx, seq):
    if is_unknown(seq):
        return seq
    out = []
    for v in seq:
        out.extend(v if isinstance(v, list) else [v])
    return out


def _int(ctx, v):
    return int(float(v)) if isinstance(v, str) else int(v)


def _bool(ctx, v):
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return bool(v)


def _json(ctx, v):
    if is_unknown(v):
        return v
    return json.loads(v)


def _string(ctx, v):
    return _arm_string(v)


def _intersection(ctx, *args):
    if any(is_unknown(a) for a in args):
        return next(a for a in args if is_unknown(a))
    if all(isinstance(a, dict) for a in args):
        keys = set(args[0])
        for a in args[1:]:
            keys &= {k for k, v in a.items() if args[0].get(k) == v}
        return {k: args[0][k] for k in keys}
    out = [v for v in args[0] if all(v in a for a in args[1:])]
    return out


def _shallow_merge(ctx, seq):
    if is_unknown(seq):
        return seq
    out: dict = {}
    for v in seq:
        out.update(v)
    return out


def _copy_index(ctx, *args):
    name, offset = None, 0
    if args and isinstance(args[0], str):
        name = args[0]
        offset = int(args[1]) if len(args) > 1 else 0
    elif args:
        offset = int(args[0])
    if name is None:
        if None in ctx.copy_index:
            return ctx.copy_index[None] + offset
        if len(ctx.copy_index) == 1:
            return next(iter(ctx.copy_index.values())) + offset
        return Unknown("copyIndex() outside a copy loop")
    for k, v in ctx.copy_index.items():
        if k is not None and k.lower() == name.lower():
            return v + offset
    return Unknown(f"copyIndex({name}) outside its loop")


def _lambda_variables(ctx, name):
    for k, v in ctx.lambda_vars.items():
        if k.lower() == str(name).lower():
            return v
    return Unknown(f"lambda variable {name} not in scope")


def _resource_group(ctx):
    return {"id": f"/subscriptions/{SUBSCRIPTION_ID}/resourceGroups/{RESOURCE_GROUP}", "name": RESOURCE_GROUP,
            "location": ctx.region, "tags": {}, "properties": {}}


def _subscription(ctx):
    return {"id": f"/subscriptions/{SUBSCRIPTION_ID}", "subscriptionId": SUBSCRIPTION_ID,
            "tenantId": TENANT_ID, "displayName": "preflight"}


def _deployment(ctx):
    return {"name": ctx.deployment_name, "location": ctx.region, "properties": {"templateLink": None}}


def _environment(ctx):
    return {"name": "AzureCloud", "gallery": "https://gallery.azure.com/",
            "resourceManager": "https://management.azure.com/",
            "authentication": {"loginEndpoint": "https://login.microsoftonline.com/",
                               "audiences": ["https://management.core.windows.net/"]},
            "suffixes": {"storage": "core.windows.net", "keyvaultDns": ".vault.azure.net",
                         "acrLoginServer": ".azurecr.io", "sqlServerHostname": ".database.windows.net"}}


def _num(op: Callable):
    return lambda ctx, a, b: op(a, b)


_FUNCTIONS: dict[str, Callable] = {
    "parameters": lambda ctx, name: ctx.parameter(name),
    "variables": lambda ctx, name: ctx.variable(name),
    "concat": _concat,
    "format": _format,
    "equals": _equals_fn,
    "not": _not,
    "empty": _empty,
    "length": _length,
    "contains": _contains,
    "union": _union,
    "intersection": _intersection,
    "createobject": lambda ctx, *a: {a[i]: a[i + 1] for i in range(0, len(a), 2)},
    "createarray": lambda ctx, *a: list(a),
    "array": lambda ctx, v: v if isinstance(v, list) else [v],
    "json": _json,
    "string": _string,
    "int": _int,
    "float": lambda ctx, v: float(v),
    "bool": _bool,
    "null": lambda ctx: None,
    "true": lambda ctx: True,
    "false": lambda ctx: False,
    "tolower": lambda ctx, v: str(v).lower(),
    "toupper": lambda ctx, v: str(v).upper(),
    "trim": lambda ctx, v: str(v).strip(),
    "replace": lambda ctx, s, a, b: str(s).replace(str(a), str(b)),
    "split": lambda ctx, s, sep: str(s).split(sep) if isinstance(sep, str) else re.split("|".join(map(re.escape, sep)), str(s)),
    "join": lambda ctx, seq, sep: str(sep).join(_arm_string(v) for v in seq),
    "substring": lambda ctx, s, start, length=None: str(s)[int(start):] if length is None else str(s)[int(start):int(start) + int(length)],
    "startswith": lambda ctx, s, p: str(s).lower().startswith(str(p).lower()),
    "endswith": lambda ctx, s, p: str(s).lower().endswith(str(p).lower()),
    "indexof": lambda ctx, s, v: str(s).lower().find(str(v).lower()) if isinstance(s, str) else next((i for i, x in enumerate(s) if _equals(x, v)), -1),
    "lastindexof": lambda ctx, s, v: str(s).lower().rfind(str(v).lower()) if isinstance(s, str) else max([i for i, x in enumerate(s) if _equals(x, v)] or [-1]),
    "padleft": lambda ctx, s, n, ch=" ": _arm_string(s).rjust(int(n), str(ch)[0]),
    "first": _first,
    "last": _last,
    "take": _take,
    "skip": _skip,
    "items": _items,
    "objectkeys": _object_keys,
    "shallowmerge": _shallow_merge,
    "flatten": _flatten,
    "range": lambda ctx, start, count: list(range(int(start), int(start) + int(count))),
    "min": lambda ctx, *a: min(a[0]) if len(a) == 1 and isinstance(a[0], list) else min(a),
    "max": lambda ctx, *a: max(a[0]) if len(a) == 1 and isinstance(a[0], list) else max(a),
    "add": _num(lambda a, b: a + b),
    "sub": _num(lambda a, b: a - b),
    "mul": _num(lambda a, b: a * b),
    "div": _num(lambda a, b: int(a / b) if isinstance(a, int) and isinstance(b, int) else a / b),
    "mod": _num(lambda a, b: int(math.fmod(a, b))),
    "greater": _num(lambda a, b: a > b),
    "greaterorequals": _num(lambda a, b: a >= b),
    "less": _num(lambda a, b: a < b),
    "lessorequals": _num(lambda a, b: a <= b),
    "uniquestring": lambda ctx, *a: unique_string(*map(_arm_string, a)),
    "guid": lambda ctx, *a: str(uuid.uuid5(uuid.NAMESPACE_URL, "|".join(map(_arm_string, a)))),
    "base64": lambda ctx, v: base64.b64encode(str(v).encode()).decode(),
    "base64tostring": lambda ctx, v: base64.b64decode(str(v)).decode(),
    "uri": lambda ctx, base, rel: str(base).rstrip("/") + "/" + str(rel).lstrip("/"),
    "uricomponent": lambda ctx, v: str(v),
    "resourceid": _resource_id,
    "subscriptionresourceid": lambda ctx, *a: "/subscriptions/{}/providers/{}".format(
        SUBSCRIPTION_ID, "/".join(map(str, a))),
    "tenantresourceid": lambda ctx, *a: "/providers/" + "/".join(map(str, a)),
    "extensionresourceid": lambda ctx, base, *a: f"{base}/providers/" + "/".join(map(str, a)),
    "managementgroupresourceid": lambda ctx, *a: "/providers/Microsoft.Management/managementGroups/x/providers/" + "/".join(map(str, a)),
    "resourcegroup": _resource_group,
    "subscription": _subscription,
    "tenant": lambda ctx: {"tenantId": TENANT_ID, "countryCode": "US", "displayName": "preflight"},
    "deployment": _deployment,
    "environment": _environment,
    "copyindex": _copy_index,
    "lambdavariables": _lambda_variables,
    "filter": _lambda_apply("filter"),
    "map": _lambda_apply("map"),
    "sort": _lambda_apply("sort"),
    "toobject": _lambda_apply("toobject"),
    "mapvalues": _lambda_apply("mapvalues"),
    "groupby": _lambda_apply("groupby"),
    "reduce": _reduce,
}
