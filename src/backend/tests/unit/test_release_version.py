import asyncio
from types import SimpleNamespace

from a2a_server.agent_card import build_agent_card
from api.routes import health_check, root
from core.version import VERSION


def test_api_health_and_agent_card_report_shared_version(monkeypatch) -> None:
    monkeypatch.setattr("core.persistence_policy.strict_persistence", lambda: False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    assert asyncio.run(root())["version"] == VERSION
    assert asyncio.run(health_check(request))["version"] == VERSION
    assert build_agent_card().version == VERSION
