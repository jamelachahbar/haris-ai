"""Declarative price catalog: resource type -> retail meters x quantities.

Most Azure resources are priced as "a meter times a quantity". Instead of a
Python pricer per type, a catalog entry (``catalog/*.yml``) describes:

- ``query``: Retail Prices API filter (the resource's region is added unless set)
- ``vars``: expressions over the resource (``sku.name``, ``p('sku.tier')``, ...)
- ``variants``: alternative component lists chosen by a ``when`` expression
- ``components``: one per meter, either fixed (``quantity``) or usage-based (``usage``)
- ``unit``: the unit the meter must be billed in, so a changed meter fails closed

The same fail-closed rules as the hand-written pricers apply: an ambiguous or
missing meter, an unresolved value or a unit mismatch makes the resource
``unknown``, never zero. A usage-based component without a usage figure is left
out of the total and named in the note, so a fixed fee is never hidden behind
a missing usage number and a usage cost is never shown as zero.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .arm_eval import contains_unknown, get_ci, is_unknown
from .model import ASSUMED, EXACT, FREE, OBSERVED, UNKNOWN, Component, Priced, Resource
from .prices import DAYS_PER_MONTH, HOURS_PER_MONTH, PriceBook, PriceLookupError, parse_unit, per_unit, select

D0 = Decimal(0)


class Unresolved(Exception):
    """A value the template only knows at deployment time."""


class CatalogError(ValueError):
    """A malformed catalog entry (caught by the tests, never at review time)."""


# ── Expressions ──────────────────────────────────────────────────────────

_ALLOWED = (ast.Expression, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.IfExp, ast.Call, ast.Name,
            ast.Load, ast.Attribute, ast.Constant, ast.Subscript, ast.List, ast.Tuple, ast.And, ast.Or, ast.Not,
            ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.USub, ast.Eq, ast.NotEq, ast.Lt,
            ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot)


class _Obj:
    """Case-insensitive attribute access over template dicts."""

    def __init__(self, value: Any):
        self.value = value

    def get(self, key: str) -> Any:
        return get_ci(self.value, key) if isinstance(self.value, dict) else None


def _num(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    return value


def _path(root: Any, path: str, default: Any = None) -> Any:
    value = root
    for part in str(path).split("."):
        if isinstance(value, list):
            try:
                value = value[int(part)]
            except (ValueError, IndexError):
                return default
            continue
        if not isinstance(value, dict):
            return default
        value = get_ci(value, part)
        if value is None:
            return default
    if is_unknown(value) or (isinstance(value, (dict, list)) and contains_unknown(value)):
        raise Unresolved(path)
    return value


@lru_cache(maxsize=1024)
def _compile(expr: str) -> ast.Expression:
    tree = ast.parse(str(expr), mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise CatalogError(f"expression not allowed: {expr!r} ({type(node).__name__})")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise CatalogError(f"expression not allowed: {expr!r}")
    return tree


class Scope:
    def __init__(self, resource: Resource, variables: dict[str, Any] | None = None):
        self.resource = resource
        self.vars = variables if variables is not None else {}
        self.doc = {"sku": resource.sku or {}, "properties": resource.properties or {}, "kind": resource.kind,
                    "name": resource.name, "location": resource.location, "tags": resource.tags}

    def p(self, path: str, default: Any = None) -> Any:
        """Path lookup; a bare path reads properties, ``sku.x``/``kind`` read the top level."""
        head = str(path).split(".", 1)[0].lower()
        root = self.doc if head in ("sku", "properties", "kind", "name", "location", "tags") \
            else self.doc["properties"]
        return _path(root, path, default)

    def eval(self, expr: Any) -> Any:
        if not isinstance(expr, str):
            return _num(expr)
        return self._node(_compile(expr).body)

    def _node(self, node: ast.AST) -> Any:  # noqa: C901 - a small interpreter
        if isinstance(node, ast.Constant):
            return _num(node.value)
        if isinstance(node, ast.Name):
            names = {"hours": HOURS_PER_MONTH, "days": DAYS_PER_MONTH, "month": Decimal(1), "true": True,
                     "false": False, "none": None}
            if node.id in self.vars:
                return self.vars[node.id]
            if node.id in names:
                return names[node.id]
            if node.id in ("sku", "properties", "tags"):
                value = self.doc[node.id]
                if is_unknown(value):
                    raise Unresolved(node.id)
                return _Obj(value)
            if node.id in ("kind", "name", "location"):
                return self.doc[node.id]
            raise CatalogError(f"unknown name {node.id!r}")
        if isinstance(node, ast.Attribute):
            base = self._node(node.value)
            if not isinstance(base, _Obj):
                return None
            value = base.get(node.attr)
            if is_unknown(value) or (isinstance(value, (dict, list)) and contains_unknown(value)):
                raise Unresolved(node.attr)
            return _Obj(value) if isinstance(value, dict) else _num(value)
        if isinstance(node, ast.Subscript):
            base = self._node(node.value)
            key = self._node(node.slice)
            raw = base.value if isinstance(base, _Obj) else base
            try:
                value = raw[int(key)] if isinstance(raw, list) else get_ci(raw, str(key))
            except (TypeError, ValueError, IndexError):
                return None
            return _Obj(value) if isinstance(value, dict) else _num(value)
        if isinstance(node, (ast.List, ast.Tuple)):
            return [self._node(e) for e in node.elts]
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                value: Any = True
                for v in node.values:
                    value = self._node(v)
                    if not value:
                        return value
                return value
            value = None
            for v in node.values:
                value = self._node(v)
                if value:
                    return value
            return value
        if isinstance(node, ast.UnaryOp):
            value = self._node(node.operand)
            return (not value) if isinstance(node.op, ast.Not) else -value
        if isinstance(node, ast.IfExp):
            return self._node(node.body) if self._node(node.test) else self._node(node.orelse)
        if isinstance(node, ast.BinOp):
            left, right = self._node(node.left), self._node(node.right)
            if isinstance(node.op, ast.Add) and (isinstance(left, str) or isinstance(right, str)):
                return f"{left}{right}"
            if left is None or right is None:
                raise Unresolved("arithmetic on a missing value")
            ops = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
                   ast.Div: lambda a, b: a / b, ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b}
            return ops[type(node.op)](left, right)
        if isinstance(node, ast.Compare):
            left = self._node(node.left)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = self._node(comparator)
                if isinstance(left, str) and isinstance(right, str):
                    left_c, right_c = left.lower(), right.lower()
                elif isinstance(right, list) and isinstance(left, str):
                    left_c, right_c = left.lower(), [r.lower() if isinstance(r, str) else r for r in right]
                else:
                    left_c, right_c = left, right
                ok = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b, ast.Lt: lambda a, b: a < b,
                      ast.LtE: lambda a, b: a <= b, ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
                      ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
                      ast.Is: lambda a, b: a is b, ast.IsNot: lambda a, b: a is not b}[type(op)](left_c, right_c)
                if not ok:
                    return False
                left = right
            return True
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise CatalogError("only plain function calls are allowed")
            args = [self._node(a) for a in node.args]
            fn = node.func.id
            if fn == "p":
                return _num(self.p(*args))
            if fn == "count":  # length of a list property; missing -> default
                value = self.p(args[0], None)
                return Decimal(len(value)) if isinstance(value, list) else _num(args[1] if len(args) > 1 else 0)
            if fn == "sumof":  # sumof('properties.containers', 'properties.resources.requests.cpu')
                items = self.p(args[0], None)
                if not isinstance(items, list):
                    return Decimal(0)
                total = Decimal(0)
                for item in items:
                    value = _path(item, str(args[1]), None)
                    if value is None:
                        continue
                    try:
                        total += Decimal(str(value))
                    except (InvalidOperation, ValueError):
                        raise Unresolved(str(args[1])) from None
                return total
            if fn == "exists":  # exists('microsoft.x/y'): another resource of that type is in the environment
                return str(args[0]).lower() in (self.vars.get("_types") or set())
            if fn == "lower":
                return str(args[0] or "").lower()
            if fn == "upper":
                return str(args[0] or "").upper()
            if fn == "has":  # case-insensitive substring
                return str(args[1]).lower() in str(args[0] or "").lower()
            if fn in ("min", "max"):
                vals = [a for a in args if a is not None]
                return (min if fn == "min" else max)(vals) if vals else None
            if fn == "ceil":
                value = Decimal(str(args[0]))
                return value.to_integral_value(rounding="ROUND_CEILING")
            if fn == "num":
                try:
                    return Decimal(str(args[0]))
                except (InvalidOperation, ValueError):
                    return _num(args[1]) if len(args) > 1 else None
            if fn == "str":
                value = args[0]
                return f"{value.normalize():f}" if isinstance(value, Decimal) else str(value)
            if fn == "pow":
                return Decimal(args[0]) ** int(args[1])
            if fn == "before":  # text before the first separator: before('Premium_LRS', '_') -> 'Premium'
                return str(args[0] or "").split(str(args[1]), 1)[0]
            if fn == "after":  # text after the last separator: after('Standard_Small', '_') -> 'Small'
                return str(args[0] or "").rsplit(str(args[1]), 1)[-1]
            if fn == "re":  # re(text, pattern, group): regex group or None
                found = re.search(str(args[1]), str(args[0] or ""))
                return found.group(int(args[2]) if len(args) > 2 else 0) if found else None
            if fn == "disktier":  # managed disk size tier number for a size in GB
                size = Decimal(str(args[0] or 0))
                for limit, tier in ((4, 1), (8, 2), (16, 3), (32, 4), (64, 6), (128, 10), (256, 15), (512, 20),
                                    (1024, 30), (2048, 40), (4096, 50), (8192, 60), (16384, 70), (32767, 80)):
                    if size <= limit:
                        return Decimal(tier)
                return None
            if fn == "default":
                return args[0] if args[0] not in (None, "") else args[1]
            raise CatalogError(f"unknown function {fn!r}")
        raise CatalogError(f"unsupported expression node {type(node).__name__}")

    def text(self, template: str) -> str:
        def sub(match: re.Match) -> str:
            value = self.eval(match.group(1))
            if isinstance(value, Decimal):
                return f"{value.normalize():f}"
            return "" if value is None else str(value)
        return re.sub(r"\{([^{}]+)\}", sub, str(template))


# ── Entries ──────────────────────────────────────────────────────────────

def _norm(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


@dataclass
class Entry:
    type: str
    service: str
    query: dict[str, str]
    vars: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    note: str = ""
    free_when: str | None = None
    free_note: str = ""
    unknown_when: list[dict] = field(default_factory=list)
    variants: list[dict] = field(default_factory=list)
    components: list[dict] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)


def _parse(type_name: str, raw: dict) -> Entry:
    if not isinstance(raw, dict) or "service" not in raw or "query" not in raw:
        raise CatalogError(f"{type_name}: needs service and query")
    if not raw.get("components") and not raw.get("variants") and not raw.get("free_when"):
        raise CatalogError(f"{type_name}: needs components or variants")
    return Entry(type=type_name.lower(), service=raw["service"], query=dict(raw["query"]),
                 vars=dict(raw.get("vars") or {}), summary=raw.get("summary", ""), note=raw.get("note", ""),
                 free_when=raw.get("free_when"), free_note=raw.get("free_note", ""),
                 unknown_when=list(raw.get("unknown_when") or []), variants=list(raw.get("variants") or []),
                 components=list(raw.get("components") or []), samples=list(raw.get("samples") or []))


def load(paths: list[Path] | None = None) -> dict[str, Entry]:
    """Built-in catalog files plus optional extra files (later files override earlier entries)."""
    texts: list[tuple[str, str]] = []
    base = resources.files("haris_preflight") / "catalog"
    for item in sorted(base.iterdir(), key=lambda i: i.name):
        if item.name.endswith((".yml", ".yaml")):
            texts.append((item.name, item.read_text(encoding="utf-8")))
    for path in paths or []:
        texts.append((str(path), Path(path).read_text(encoding="utf-8")))
    entries: dict[str, Entry] = {}
    for name, text in texts:
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise CatalogError(f"{name}: expected a mapping of resource types")
        for type_name, raw in data.items():
            entries[str(type_name).lower()] = _parse(str(type_name), raw)
    return entries


@lru_cache(maxsize=1)
def builtin() -> dict[str, Entry]:
    return load()


# ── Pricing ──────────────────────────────────────────────────────────────

_UNIT_WORDS = {
    "hour": ("hour",), "day": ("day",), "month": ("month",), "gb": ("gb",), "gib": ("gib", "gb"),
    "tb": ("tb",), "count": ("",), "unit": ("",), "request": ("",), "vcore": ("hour",),
}


def _unit_ok(item: dict, unit: str) -> bool:
    _, base = parse_unit(item.get("unitOfMeasure", ""))
    want = _UNIT_WORDS.get(unit.lower(), (unit.lower(),))
    if want == ("",):
        return not any(w in base for w in ("hour", "day", "month", "gb", "tb"))
    return any(w in base for w in want)


def _matcher(scope: Scope, spec: Any):
    if isinstance(spec, str):
        spec = {"meterName": spec}
    if not isinstance(spec, dict):
        raise CatalogError(f"bad meter spec {spec!r}")
    exact = {k: _norm(scope.text(v)) for k, v in spec.items()
             if k in ("meterName", "skuName", "productName", "unitOfMeasure")}
    contains = [_norm(scope.text(w)) for w in spec.get("contains", [])]
    exclude = [_norm(scope.text(w)) for w in spec.get("exclude", [])]

    def pred(item: dict) -> bool:
        if any(_norm(item.get(k)) != v for k, v in exact.items()):
            return False
        text = _norm(" ".join(str(item.get(k, "")) for k in ("productName", "skuName", "meterName")))
        return all(w in text for w in contains) and not any(w in text for w in exclude)

    label = ", ".join(f"{k}={v}" for k, v in exact.items()) or ", ".join(contains)
    return pred, label


def _items(entry: Entry, scope: Scope, book: PriceBook, region: str, query: dict | None) -> list[dict]:
    filters = {k: scope.text(v) for k, v in (query or entry.query).items()}
    filters.setdefault("armRegionName", region)
    filters.setdefault("priceType", "Consumption")
    filters = {k: v for k, v in filters.items() if v != ""}
    return book.items(filters)


def price_entry(entry: Entry, resource: Resource, book: PriceBook, usage) -> Priced:  # usage: pricers.Usage
    service = entry.service
    region = resource.location
    try:
        variables: dict[str, Any] = {}
        scope = Scope(resource, variables)
        for name, expr in entry.vars.items():
            variables[name] = scope.eval(expr)
        summary = scope.text(entry.summary) if entry.summary else ""
        for rule in entry.unknown_when:
            if scope.eval(rule["if"]):
                return Priced(resource, UNKNOWN, service=service, summary=summary, note=scope.text(rule["note"]))
        if entry.free_when and scope.eval(entry.free_when):
            return Priced(resource, FREE, monthly=D0, service=service, summary=summary,
                          note=scope.text(entry.free_note) if entry.free_note else "No charge")
        components = entry.components
        note = entry.note
        query = None
        for variant in entry.variants:
            if "when" not in variant or scope.eval(variant["when"]):
                components = variant.get("components", components)
                note = variant.get("note", note)
                query = variant.get("query")
                if variant.get("unknown"):
                    return Priced(resource, UNKNOWN, service=service, summary=summary,
                                  note=scope.text(variant["unknown"]))
                if variant.get("free"):
                    return Priced(resource, FREE, monthly=D0, service=service, summary=summary,
                                  note=scope.text(variant["free"]))
                break
        note = scope.text(note) if note else ""
    except Unresolved as exc:
        return Priced(resource, UNKNOWN, service=service, note=f"{exc} is only known at deployment time")

    try:
        items = _items(entry, scope, book, region, query)
    except PriceLookupError as exc:
        return Priced(resource, UNKNOWN, service=service, summary=summary, note=str(exc))
    except Unresolved as exc:
        return Priced(resource, UNKNOWN, service=service, summary=summary,
                      note=f"{exc} is only known at deployment time")

    priced: list[Component] = []
    missing: list[str] = []
    assumptions: list[str] = []
    basis = EXACT
    for spec in components:
        try:
            if "when" in spec and not scope.eval(spec["when"]):
                continue
            label = scope.text(spec["label"])
            if "usage" in spec:
                field_name = spec["usage"]
                found = usage.number(resource, field_name)
                if found is None:
                    if spec.get("default") is None:
                        missing.append(f"{label.lower()} (set `{field_name}` in cost-policy usage)")
                        continue
                    amount, comp_basis = Decimal(str(spec["default"])), ASSUMED
                    assumptions.append(f"{resource.module}: {field_name} {amount} (catalog default)")
                else:
                    amount, comp_basis = found
                    assumptions.append(f"{resource.module}: {field_name} {amount}")
                factor = scope.eval(spec.get("quantity", 1))
                quantity = amount * Decimal(str(factor))
            else:
                comp_basis = EXACT
                quantity = scope.eval(spec["quantity"])
                if quantity is None:
                    raise Unresolved(label)
                quantity = Decimal(str(quantity))
            if quantity <= 0 and not spec.get("allow_zero"):
                continue
            pred, wanted = _matcher(scope, spec["meter"])
            comp_query = spec.get("query") or query or entry.query
            comp_items = _items(entry, scope, book, region, comp_query) if spec.get("query") else items
            item = select(comp_items, region if comp_query.get("armRegionName") is None
                          else scope.text(comp_query["armRegionName"]), pred)
            if item is None:
                return Priced(resource, UNKNOWN, service=service, summary=summary,
                              note=f"No unique retail meter for {label} ({wanted})")
            if spec.get("unit") and not _unit_ok(item, spec["unit"]):
                return Priced(resource, UNKNOWN, service=service, summary=summary,
                              note=f"Meter for {label} is billed per '{item.get('unitOfMeasure')}', "
                                   f"expected {spec['unit']}")
            rate = per_unit(item) * Decimal(str(scope.eval(spec.get("rate_factor", 1))))
            priced.append(Component(label, quantity, spec.get("unit", ""), rate, item.get("meterName", ""),
                                    comp_basis))
            if comp_basis == ASSUMED or (comp_basis == OBSERVED and basis == EXACT):
                basis = comp_basis if basis != ASSUMED else ASSUMED
        except Unresolved as exc:
            return Priced(resource, UNKNOWN, service=service, summary=summary,
                          note=f"{exc} is only known at deployment time")
        except PriceLookupError as exc:
            return Priced(resource, UNKNOWN, service=service, summary=summary, note=str(exc))
    if not priced:
        why = "Usage-based: " + "; ".join(missing) if missing else "No billable component applies"
        return Priced(resource, UNKNOWN, service=service, summary=summary, note=why)
    total = sum((c.monthly for c in priced), D0)
    if missing:
        note = (note + " " if note else "") + "Not included: " + "; ".join(missing) + "."
    return Priced(resource, basis, monthly=total, components=priced, service=service, summary=summary,
                  note=note, assumptions=assumptions)


def sample_resources(entries: dict[str, Entry] | None = None, region: str = "eastus2"):
    """(Resource, usage dict) for every catalog sample, used by the self-check and the tests."""
    for entry in (entries or builtin()).values():
        for i, sample in enumerate(entry.samples):
            r = Resource(f"sample/{entry.type}/{i}", entry.type, f"sample{i}", f"sample{i}", region,
                         sku=sample.get("sku") or {}, kind=sample.get("kind", ""),
                         properties=sample.get("properties") or {})
            yield entry, r, sample.get("usage") or {}, sample.get("expect")
