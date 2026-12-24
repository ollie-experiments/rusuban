from starlette.testclient import TestClient

from rusuban import server


def test_ping_returns_the_commit_without_a_token(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RUSUBAN_TOKEN", "test-token")
    monkeypatch.setattr(server, "COMMIT", "abc123")
    with TestClient(server.create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/ping").json() == {"commit": "abc123"}
        assert client.get("/sync/smoke").status_code == 401


def test_extra_hosts_can_be_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RUSUBAN_TOKEN", "test-token")
    monkeypatch.setenv("RUSUBAN_ALLOWED_HOSTS", "anki.example.com, other.example.com")
    headers = {
        "authorization": "Bearer test-token",
        "accept": "application/json, text/event-stream",
    }
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    with TestClient(server.create_app(), base_url="https://anki.example.com") as client:
        assert client.post("/mcp", json=request, headers=headers).status_code == 200
        assert client.get("/ping", headers={"host": "evil.example"}).status_code == 400
