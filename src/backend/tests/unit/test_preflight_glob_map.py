from services.preflight_hub.glob_map import parse_glob_map


def test_json_and_plain_text_agree():
    assert parse_glob_map('{"a/*": ["x", "y"], "b": "z"}') == {"a/*": ["x", "y"], "b": ["z"]}
    assert parse_glob_map(" a/* = x , y ; b=z ;") == {"a/*": ["x", "y"], "b": ["z"]}


def test_order_is_kept_so_first_match_wins():
    assert list(parse_glob_map("a/web-*=1;a/*=2")) == ["a/web-*", "a/*"]


def test_empty_and_malformed():
    assert parse_glob_map("  ") == {}
    for bad in ("not json", "{bad", "[1]", "=x", "a=1;oops"):
        assert parse_glob_map(bad) is None, bad
