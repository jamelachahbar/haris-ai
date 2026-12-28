"""Tests for the render_widget tool and its HTML validator."""

import inspect
import json
import queue

from services.widget_validator import MAX_WIDGET_CHARS, WIDGET_CSP, validate_widget_html
from user_functions.render_widget_tool import (
    MAX_WIDGETS_PER_TURN,
    WIDGET_BRIDGE,
    make_render_widget,
)

GOOD_WIDGET = """<div id="kpi">Total <b id="v"></b></div>
<canvas id="c"></canvas>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<script>document.getElementById('v').textContent = '€12k';</script>"""


def _event_payload(sse: str) -> dict:
    data = json.loads(sse.split("data: ", 1)[1].strip())
    return json.loads(data["content"])


class TestValidator:
    def test_accepts_self_contained_widget_with_allowed_cdn(self):
        assert validate_widget_html(GOOD_WIDGET) == []

    def test_rejects_empty(self):
        assert validate_widget_html("   ") == ["The widget HTML is empty."]

    def test_rejects_oversized(self):
        errors = validate_widget_html("<div>" + "x" * MAX_WIDGET_CHARS + "</div>")
        assert any("limit is" in e for e in errors)

    def test_rejects_network_storage_and_escape_attempts(self):
        html = """<script>
        fetch('https://evil.example/x');
        localStorage.setItem('a', 1);
        window.top.location = 'https://evil.example';
        eval('1');
        </script>"""
        errors = " ".join(validate_widget_html(html))
        assert "fetch" in errors
        assert "storage" in errors
        assert "parent page" in errors
        assert "eval" in errors

    def test_rejects_scripts_from_unlisted_hosts_and_plain_http(self):
        for src in ("https://evil.example/lib.js", "http://cdn.jsdelivr.net/npm/x.js", "//unpkg.com/x.js"):
            errors = validate_widget_html(f'<script src="{src}"></script>')
            assert any("not an allowed source" in e for e in errors), src

    def test_rejects_frames_forms_and_fixed_position(self):
        errors = " ".join(validate_widget_html(
            '<iframe src="https://cdn.jsdelivr.net/x"></iframe><form></form><div style="position: fixed"></div>'
        ))
        assert "Nested frames" in errors
        assert "Forms" in errors
        assert "position: fixed" in errors

    def test_rejects_javascript_urls_but_allows_data_uris(self):
        assert any("javascript:" in e for e in validate_widget_html('<a href="javascript:alert(1)">x</a>'))
        assert validate_widget_html('<img src="data:image/png;base64,AAAA" alt="">') == []

    def test_only_google_fonts_may_be_imported(self):
        assert validate_widget_html("<style>@import url('https://fonts.googleapis.com/css2?family=Inter');</style>") == []
        assert validate_widget_html("<style>@import url('https://evil.example/a.css');</style>")

    def test_detects_truncated_script(self):
        assert any("truncated" in e for e in validate_widget_html("<script>var a = 1;"))

    def test_declared_csp_blocks_network_and_lists_only_allowed_hosts(self):
        assert WIDGET_CSP["connectDomains"] == []
        assert all(d.startswith("https://") for d in WIDGET_CSP["resourceDomains"])


class TestRenderWidgetTool:
    def test_emits_mcp_ui_event_with_bridge_and_csp(self):
        q: queue.Queue = queue.Queue()
        state: dict = {}
        tool = make_render_widget(q, state)

        result = json.loads(tool(title="Compute spend vs budget", widget_html=GOOD_WIDGET))

        assert result["rendered"] is True
        payload = _event_payload(q.get_nowait())
        assert payload["type"] == "mcp_ui"
        assert payload["resourceUri"] == f"ui://haris-widgets/{result['widget_id']}"
        assert payload["chartUrl"] == f"widget://{result['widget_id']}"
        assert payload["html"].startswith(WIDGET_BRIDGE)
        assert GOOD_WIDGET in payload["html"]
        assert payload["meta"]["csp"] == WIDGET_CSP
        assert payload["meta"]["title"] == "Compute spend vs budget"
        assert state == {"widget_count": 1, "had_mcp_ui": True}

    def test_bridge_goes_inside_head_when_present(self):
        q: queue.Queue = queue.Queue()
        make_render_widget(q)(title="t", widget_html="<html><head><title>x</title></head><body>hi</body></html>")
        html = _event_payload(q.get_nowait())["html"]
        assert html.startswith("<html><head>" + WIDGET_BRIDGE + "<title>")

    def test_invalid_widget_returns_errors_and_emits_nothing(self):
        q: queue.Queue = queue.Queue()
        result = json.loads(make_render_widget(q)(title="", widget_html="<script>fetch('/x')</script>"))
        assert result["rendered"] is False
        assert result["errors"][0] == "Provide a short title."
        assert any("fetch" in e for e in result["errors"])
        assert "hint" in result
        assert q.empty()

    def test_limits_widgets_per_turn(self):
        q: queue.Queue = queue.Queue()
        tool = make_render_widget(q, {})
        for _ in range(MAX_WIDGETS_PER_TURN):
            assert json.loads(tool(title="t", widget_html=GOOD_WIDGET))["rendered"] is True
        over = json.loads(tool(title="t", widget_html=GOOD_WIDGET))
        assert over["rendered"] is False
        assert q.qsize() == MAX_WIDGETS_PER_TURN

    def test_tool_keeps_name_docs_and_signature_for_schema_generation(self):
        tool = make_render_widget(queue.Queue())
        assert tool.__name__ == "render_widget"
        assert "widget-design" in tool.__doc__
        assert list(inspect.signature(tool).parameters) == ["title", "widget_html", "description"]
