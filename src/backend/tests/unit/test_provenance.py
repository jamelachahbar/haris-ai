"""Tests for provenance metadata and its preservation by tool_output_guard."""
import json
from dataclasses import fields
from datetime import datetime, timezone

import pytest

from services import tool_output_guard as guard
from services.provenance import (
    PROVENANCE_KEY,
    Provenance,
    compute_query_hash,
    get_provenance,
    with_provenance,
)

AS_OF = "2026-09-30T00:00:00Z"


def _rows(n, pad=""):
    return [{"ResourceId": f"r{i}{pad}", "EffectiveCost": float(i)} for i in range(n)]


def _prov_result(result, **kw):
    kw.setdefault("source", "adx:finops-hub")
    kw.setdefault("as_of", AS_OF)
    return with_provenance(result, **kw)


@pytest.fixture
def small_budget(monkeypatch):
    monkeypatch.setattr(guard, "MAX_ROWS", 5)
    monkeypatch.setattr(guard, "MAX_CHARS", 2000)


# ── provenance module ────────────────────────────────────────────────────────


def test_dataclass_has_exact_fields():
    assert [f.name for f in fields(Provenance)] == [
        "source", "scope", "window", "currency", "as_of", "query_hash", "row_count", "cost_metric",
    ]


def test_query_hash_is_deterministic_and_whitespace_insensitive():
    a = compute_query_hash("Costs | where x == 'secret-value'\n| take 10")
    b = compute_query_hash("  Costs   | where x == 'secret-value' | take 10 ")
    assert a == b
    assert a.startswith("sha256:") and len(a) == len("sha256:") + 64
    assert "secret-value" not in a
    assert compute_query_hash("costs | take 10") != compute_query_hash("Costs | take 10")


def test_query_hash_for_mapping_is_key_order_independent():
    assert compute_query_hash({"b": 1, "a": [1, 2]}) == compute_query_hash({"a": [1, 2], "b": 1})
    assert compute_query_hash(None) is None
    assert compute_query_hash("   ") is None


def test_with_provenance_dict_preserves_keys_and_does_not_mutate():
    original = {"total": 42.0, "rows": _rows(3)}
    out = with_provenance(
        original,
        source="cost-management",
        scope="/subscriptions/sub-a",
        window="2026-09-01/2026-09-30",
        currency="USD",
        as_of=datetime(2026, 9, 30, tzinfo=timezone.utc),
        query="Costs | take 3",
        cost_metric="EffectiveCost",
    )
    assert PROVENANCE_KEY not in original
    assert out["total"] == 42.0 and out["rows"] == original["rows"]
    assert out[PROVENANCE_KEY] == {
        "source": "cost-management",
        "scope": "/subscriptions/sub-a",
        "window": "2026-09-01/2026-09-30",
        "currency": "USD",
        "as_of": AS_OF,
        "query_hash": compute_query_hash("Costs | take 3"),
        "row_count": 3,
        "cost_metric": "EffectiveCost",
    }
    json.dumps(out)  # JSON-serializable


def test_with_provenance_wraps_list_and_scalars():
    rows = _rows(4)
    out = _prov_result(rows)
    assert out["rows"] is rows and out[PROVENANCE_KEY]["row_count"] == 4
    assert _prov_result("text")["result"] == "text"


def test_with_provenance_does_not_clobber_foreign_provenance_key():
    original = {"provenance": "user-supplied field", "x": 1}
    out = _prov_result(original)
    assert out["result"] == original
    assert get_provenance(out)["source"] == "adx:finops-hub"


def test_with_provenance_refreshes_existing_block():
    first = _prov_result({"x": 1}, currency="USD")
    second = _prov_result(first, currency="EUR")
    assert second["x"] == 1 and second[PROVENANCE_KEY]["currency"] == "EUR"


def test_signature_is_integration_contract():
    import inspect

    params = inspect.signature(with_provenance).parameters
    assert list(params) == [
        "result", "source", "scope", "window", "currency", "as_of", "query", "row_count", "cost_metric",
    ]
    assert all(params[n].kind is inspect.Parameter.KEYWORD_ONLY for n in list(params)[1:])
    assert params["source"].default is inspect.Parameter.empty


def test_query_is_hashed_and_never_emitted():
    query = "Costs | where SubAccountId == 'secret-sub' | take 5"
    out = _prov_result({"x": 1}, query=query)
    assert out[PROVENANCE_KEY]["query_hash"] == compute_query_hash(query)
    assert "query" not in out[PROVENANCE_KEY]
    assert "secret-sub" not in json.dumps(out)


def test_explicit_row_count_wins():
    out = _prov_result(_rows(2), row_count=99)
    assert out[PROVENANCE_KEY]["row_count"] == 99


def test_source_is_required():
    with pytest.raises(TypeError):
        with_provenance({"x": 1})
    with pytest.raises(ValueError):
        with_provenance({"x": 1}, source="")


# ── guard: existing behavior without provenance ───────────────────────────────


def test_guard_without_provenance_row_cap_unchanged(small_budget):
    out = guard._shrink(_rows(10), "t")
    assert out["_truncated"] is True and out["_original_row_count"] == 10
    assert [r["EffectiveCost"] for r in out["rows"]] == [9.0, 8.0, 7.0, 6.0, 5.0]
    assert PROVENANCE_KEY not in out


def test_guard_without_provenance_char_cap_unchanged(small_budget):
    big = {"blob": "x" * 5000}
    out = guard._shrink(big, "t")
    assert isinstance(out, str) and out.startswith(json.dumps(big)[:2000])
    assert "truncated" in out
    small = {"a": 1}
    assert guard._shrink(small, "t") is small
    assert guard._shrink("x" * 10, "t") == "x" * 10


# ── guard: provenance preservation ─────────────────────────────────────────────


def test_guard_passes_small_provenance_result_unchanged(small_budget):
    value = _prov_result({"rows": _rows(3), "total": 3.0})
    assert guard._shrink(value, "t") is value


def test_guard_row_truncation_keeps_provenance(small_budget):
    value = _prov_result(_rows(20), query="Costs | take 20", currency="USD")
    out = guard._shrink(value, "t")
    assert out[PROVENANCE_KEY] == value[PROVENANCE_KEY]
    assert out[PROVENANCE_KEY]["row_count"] == 20  # describes full result
    assert out["_truncated"] is True
    assert out["_original_row_count"] == 20 and out["_kept_row_count"] == 5
    assert [r["EffectiveCost"] for r in out["rows"]] == [19.0, 18.0, 17.0, 16.0, 15.0]


def test_guard_row_truncation_preserves_other_keys(small_budget):
    value = _prov_result({"summary": {"total": 1.0}, "rows": _rows(8), "items": _rows(7)})
    out = guard._shrink(value, "t")
    assert out["summary"] == {"total": 1.0}
    assert len(out["rows"]) == 5 and len(out["items"]) == 5
    assert out["_truncated_rows"] == {
        "rows": {"original_row_count": 8, "kept_row_count": 5},
        "items": {"original_row_count": 7, "kept_row_count": 5},
    }
    assert get_provenance(out) is not None


def test_guard_char_truncation_trims_rows_and_keeps_provenance(small_budget):
    value = _prov_result(_rows(5, pad="-" + "p" * 500))
    out = guard._shrink(value, "t")
    assert len(json.dumps(out)) <= guard.MAX_CHARS
    assert out[PROVENANCE_KEY] == value[PROVENANCE_KEY]
    assert 0 < out["_kept_row_count"] < 5 and out["_original_row_count"] == 5
    assert out["rows"][0]["EffectiveCost"] == 4.0  # highest cost kept


def test_guard_char_truncation_non_row_payload_keeps_provenance(small_budget):
    value = _prov_result({"blob": "x" * 10000, "note": "n"}, scope="/subscriptions/a")
    out = guard._shrink(value, "t")
    assert isinstance(out, dict)
    assert out[PROVENANCE_KEY] == value[PROVENANCE_KEY]
    assert out["_truncated"] is True and "truncated" in out["_truncation_note"]
    assert out["_truncated_payload"].startswith('{"blob": "xxx')
    assert len(json.dumps(out)) <= guard.MAX_CHARS


def test_guard_handles_json_string_with_provenance(small_budget):
    value = json.dumps(_prov_result(_rows(20)))
    out = guard._shrink(value, "t")
    assert isinstance(out, str)
    parsed = json.loads(out)
    assert parsed[PROVENANCE_KEY]["row_count"] == 20
    assert parsed["_kept_row_count"] == 5


def test_guard_small_json_string_with_provenance_unchanged(small_budget):
    value = json.dumps(_prov_result(_rows(2)))
    assert guard._shrink(value, "t") is value


def test_guard_json_string_with_foreign_provenance_uses_char_cap(small_budget):
    value = json.dumps({"provenance": "nope", "blob": "x" * 5000})
    out = guard._shrink(value, "t")
    assert isinstance(out, str) and "truncated" in out and len(out) < 2400
