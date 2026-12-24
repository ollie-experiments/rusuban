from starlette.testclient import TestClient

from rusuban import server


def test_ping_returns_the_commit_without_a_token(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RUSUBAN_TOKEN", "test-token")
    monkeypatch.setattr(server, "COMMIT", "abc123")
    with TestClient(server.create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/ping").json() == {"commit": "abc123"}
        assert client.get("/sync/smoke").status_code == 401
