import os
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from auth.dependencies import get_optional_user
from auth.models import UserSession
from utils import file_generator as files


@pytest.fixture
def storage(monkeypatch, tmp_path):
    private = tmp_path / "private" / "downloads"
    legacy = tmp_path / "static" / "downloads"
    private.mkdir(parents=True)
    legacy.mkdir(parents=True)
    monkeypatch.setattr(files, "DOWNLOAD_DIR", private)
    monkeypatch.setattr(files, "LEGACY_DOWNLOAD_DIR", legacy)
    monkeypatch.setenv("DOWNLOAD_TOKEN_SECRET", "synthetic-export-secret")
    return private, legacy


def test_no_secret_fails_closed(monkeypatch):
    monkeypatch.delenv("DOWNLOAD_TOKEN_SECRET", raising=False)
    monkeypatch.delenv("AUTH_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="Configure"):
        files.make_download_token("test.csv")
    assert not files.verify_download_token("test.csv", "9999999999.invalid")


def test_secret_precedence(monkeypatch):
    monkeypatch.setenv("AUTH_PASSWORD", "password-one")
    monkeypatch.setenv("DOWNLOAD_TOKEN_SECRET", "explicit-secret")
    token = files.make_download_token("test.csv")
    monkeypatch.setenv("AUTH_PASSWORD", "password-two")
    assert files.verify_download_token("test.csv", token)
    monkeypatch.delenv("DOWNLOAD_TOKEN_SECRET")
    assert not files.verify_download_token("test.csv", token)


@pytest.mark.parametrize(
    "name", ["../test.csv", "..\\test.csv", "C:test.csv", "..", "", "test\x00.csv"]
)
def test_containment(storage, name):
    with pytest.raises(ValueError):
        files.export_path(name, must_exist=False)


def test_regular_files_and_cleanup(storage, tmp_path, monkeypatch):
    private, legacy = storage
    monkeypatch.chdir(tmp_path.parent)
    for root in storage:
        (root / "old.csv").write_text("old")
        os.utime(root / "old.csv", (0, 0))
        (root / "fresh.csv").write_text("fresh")
        (root / "directory.csv").mkdir()
        with pytest.raises(ValueError):
            files.export_path("directory.csv", root)
    files.cleanup_old_files(24)
    for root in storage:
        assert not (root / "old.csv").exists()
        assert (root / "fresh.csv").exists()
        assert (root / "directory.csv").is_dir()


def test_symlink_defense(storage, tmp_path):
    private, legacy = storage
    outside = tmp_path / "outside.csv"
    outside.write_text("private")
    try:
        (private / "link.csv").symlink_to(outside)
    except OSError:
        pytest.skip("Windows symlink privilege unavailable")
    with pytest.raises(ValueError):
        files.find_export("link.csv")
    files.cleanup_old_files(-1)
    assert outside.exists()


def test_full_app_static_and_api(storage, monkeypatch):
    # Import the real app but never enter its lifespan (no Azure/LLM/startup jobs).
    import agent_framework.observability as observability

    monkeypatch.setattr(observability, "enable_instrumentation", lambda **kwargs: None)
    monkeypatch.setattr(observability, "configure_otel_providers", lambda **kwargs: None)
    monkeypatch.delenv("AZURE_MONITOR_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    from main import app

    private, legacy = storage
    filename = files.generate_downloadable_file([{"value": 1}], "json")
    (legacy / "legacy.csv").write_text("legacy-data")
    mounts = [
        route for route in app.routes if hasattr(route, "app") and hasattr(route.app, "directory")
    ]
    assert [m.path for m in mounts] == ["/static/charts"]
    chart_mount = mounts[0]
    chart_root = type(private)(chart_mount.app.directory)
    chart_name = "export-security-test.png"
    chart_path = chart_root / chart_name
    chart_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    prior_overrides = dict(app.dependency_overrides)
    try:
        app.dependency_overrides[get_optional_user] = lambda: None
        client = TestClient(app)
        assert client.get("/static/charts/" + chart_name).status_code == 200
        for name in (filename, "legacy.csv"):
            assert client.get("/static/downloads/" + name).status_code == 404
            assert client.get("/api/download/" + name).status_code == 401
            token = files.make_download_token(name)
            assert client.get("/api/download/" + name, params={"token": token}).status_code == 200
        token = files.make_download_token(filename, ttl_seconds=1)
        monkeypatch.delenv("DOWNLOAD_TOKEN_SECRET")
        monkeypatch.delenv("AUTH_PASSWORD", raising=False)
        assert client.get("/api/download/" + filename, params={"token": token}).status_code == 401
        app.dependency_overrides[get_optional_user] = lambda: UserSession(
            user_id="test", username="tester", expires_at=datetime.now(UTC) + timedelta(hours=1)
        )
        assert client.get("/api/download/" + filename).status_code == 200
        assert client.get("/api/download/legacy.csv").status_code == 200
        assert client.get("/api/download/..%2Foutside.csv").status_code in (403, 404)
    finally:
        chart_path.unlink(missing_ok=True)
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prior_overrides)


def test_expired_token_is_refused(storage, monkeypatch):
    token = files.make_download_token("test.csv", ttl_seconds=1)
    expiry = int(token.split(".")[0])
    monkeypatch.setattr(files.time, "time", lambda: expiry + 1)
    assert not files.verify_download_token("test.csv", token)
