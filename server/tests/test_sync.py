"""End to end: two collections, Anki's own sync server, the real Rusuban app."""

import gzip
import json
import os
import socket
import subprocess
import sys
import time

import pytest
from anki.collection import Collection
from starlette.testclient import TestClient

import export
from rusuban import auth, queries, store
from rusuban.server import create_app


@pytest.fixture(scope="session")
def sync_endpoint(tmp_path_factory):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ | {
        "SYNC_USER1": "u:p",
        "SYNC_HOST": "127.0.0.1",
        "SYNC_PORT": str(port),
        "SYNC_BASE": str(tmp_path_factory.mktemp("syncserver")),
    }
    server = subprocess.Popen(
        [sys.executable, "-m", "anki.syncserver"], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}/"
    server.terminate()
    server.wait()


class Device:
    def __init__(self, path, endpoint):
        self.col = Collection(str(path))
        self.auth = self.col.sync_login("u", "p", endpoint)

    def sync(self, upload=False):
        out = self.col.sync_collection(self.auth, False)
        if out.required != out.NO_CHANGES:
            self.col.close_for_full_sync()
            self.col.full_upload_or_download(
                auth=self.auth, server_usn=None,
                upload=out.required == out.FULL_UPLOAD or upload,
            )
            self.col.reopen(after_full_sync=True)

    def add(self, front, back="back", deck="Default", notetype="Basic"):
        note = self.col.new_note(self.col.models.by_name(notetype))
        note.fields[0], note.fields[1] = front, back
        self.col.add_note(note, self.col.decks.id(deck))
        return note

    def review(self, rating=3):
        card = self.col.sched.getCard()
        self.col.sched.answerCard(card, rating)
        return card


@pytest.fixture
def setup(tmp_path, monkeypatch, sync_endpoint):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path / "mirror"))
    desk = Device(tmp_path / "desk.anki2", sync_endpoint)
    desk.add("first")
    desk.add("{{c1::furosemide::drug}} is a <b>loop</b> diuretic", "extra", "Med::Renal", "Cloze")
    desk.sync(upload=True)
    monkeypatch.setenv("RUSUBAN_TOKEN", "test-token")
    with TestClient(
        create_app(),
        base_url="http://127.0.0.1:8787",
        headers={"authorization": "Bearer test-token"},
    ) as client, store.account_for("test-token"):
        yield desk, client, lambda: Device(tmp_path / "phone.anki2", sync_endpoint)


def push(desk, client):
    bookmark = client.get("/sync").json()["bookmark"]
    payload = export.read(desk.col, bookmark)
    if payload is None:
        return None
    response = client.post(
        "/sync",
        content=gzip.compress(json.dumps(payload).encode()),
        headers={"content-type": "application/json", "content-encoding": "gzip"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def assert_mirrors(desk):
    """The mirror must equal what a full export would produce."""
    fresh = export.read(desk.col, None)
    with store.open_readonly() as db:
        for table in ("cards", "revlog", "decks", "notetypes"):
            mirrored = sorted(tuple(r) for r in db.execute(f"select * from {table}"))
            assert mirrored == sorted(map(tuple, fresh[table])), table
        notes = sorted(tuple(r) for r in db.execute("select * from notes"))
    assert notes == sorted(
        (i, m, t, store.plain(f), store.plain(e)) for i, m, t, f, e in fresh["notes"]
    )


def test_full_then_empty_delta(setup):
    desk, client, _ = setup
    assert push(desk, client)["full"]
    assert_mirrors(desk)
    desk.sync()
    result = push(desk, client)
    assert not result["full"]
    assert all(not any(c.values()) for c in result["counts"].values())


def test_late_phone_changes_arrive_as_delta(setup):
    desk, client, make_phone = setup
    phone = make_phone()
    phone.sync()
    victim = phone.add("to be deleted")
    phone.sync()
    desk.sync()
    push(desk, client)

    first = phone.col.get_note(phone.col.find_notes("first")[0])
    first.fields[0] = "edited on phone"
    phone.col.update_note(first)
    phone.col.remove_notes([victim.id])
    phone.review()
    phone.col.sched.suspend_cards(phone.col.find_cards("furosemide"))
    time.sleep(1.1)
    desk.add("added on desktop")  # newer than the phone's changes
    desk.sync()
    push(desk, client)  # desktop's own change goes first
    phone.sync()
    desk.sync()

    result = push(desk, client)
    assert not result["full"]
    assert result["counts"]["notes"]["deleted"] == 1
    assert result["counts"]["revlog"]["added"] == 1
    assert_mirrors(desk)


def test_nothing_is_sent_until_ankiweb_has_it(setup):
    desk, client, _ = setup
    push(desk, client)
    desk.review()
    assert push(desk, client) is None
    desk.sync()
    assert not push(desk, client)["full"]
    assert_mirrors(desk)


def test_undo_cannot_revert_a_synced_change(setup):
    """The design relies on this: otherwise undo would leave the mirror stale."""
    desk, client, _ = setup
    push(desk, client)
    desk.review()
    desk.add("new then synced")
    desk.sync()
    push(desk, client)
    before = desk.col.note_count(), desk.col.db.scalar("select count(*) from revlog")
    for _ in range(3):
        if desk.col.undo_status().undo:
            desk.col.undo()
    after = desk.col.note_count(), desk.col.db.scalar("select count(*) from revlog")
    assert before == after
    assert_mirrors(desk)


def test_schema_change_forces_full(setup):
    desk, client, _ = setup
    push(desk, client)
    model = desk.col.models.by_name("Basic")
    desk.col.models.add_field(model, desk.col.models.new_field("Hint"))
    desk.col.models.update_dict(model)
    assert push(desk, client) is None
    desk.sync(upload=True)
    assert push(desk, client)["full"]
    assert_mirrors(desk)


def test_stale_delta_is_rejected(setup):
    desk, client, _ = setup
    push(desk, client)
    payload = export.read(desk.col, store.bookmark())
    payload["base"]["usn"] -= 1
    with pytest.raises(store.Conflict):
        store.apply(payload)


def test_queries(setup):
    desk, client, _ = setup
    desk.review(1)
    desk.sync()
    push(desk, client)
    [card] = queries.search_cards(text="furosemide", deck="Med")
    assert card["front"] == "{{c1::furosemide::drug}} is a loop diuretic"
    assert card["extra"] == "extra"
    assert queries.get_note(card["note_id"])["notetype"] == "Cloze"
    assert queries.overview()["notes"] == 2
    [day] = queries.review_summary()
    assert (day["reviews"], day["new_cards"], day["again"]) == (1, 1, 1)
    with pytest.raises(Exception):
        queries.run_sql("delete from notes")
    with pytest.raises(Exception):
        queries.run_sql("attach ':memory:' as other")


def test_field_rules():
    assert export.extract(["Text", "Extra", "OME"], ["t", "e", "o"]) == ("t", "e")
    assert export.extract(["Key", "Simplified", "Meaning"], ["k", "s", "m"]) == ("s", "m")
    assert export.extract(["ID (hidden)", "Header", "Image"], ["i", "h", "p"]) == ("", "")


def test_cloze_removal():
    assert store.without_cloze("{{c1::a {{c2::b::hint}} c}}") == "a b c"


def test_host_header_is_checked(setup):
    _, client, _ = setup
    assert client.get("/sync", headers={"host": "evil.example"}).status_code == 400


def test_large_upload_is_accepted(setup):
    """A full sync is far bigger than the MCP endpoint's request limit."""
    desk, client, _ = setup
    payload = export.read(desk.col, None)
    payload["notes"][0][3] = "x" * 20_000_000
    response = client.post("/sync", json=payload)
    assert response.status_code == 200, response.text


def test_mcp_endpoint(setup):
    desk, client, _ = setup
    push(desk, client)
    headers = {"accept": "application/json, text/event-stream"}

    def rpc(method, params):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        response = client.post("/mcp", json=body, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["result"]

    names = {tool["name"] for tool in rpc("tools/list", {})["tools"]}
    assert names == {
        "overview", "list_decks", "list_tags", "search_cards",
        "get_note", "review_summary", "sql",
    }
    for name, arguments in [
        ("overview", {}), ("list_decks", {}), ("list_tags", {}),
        ("search_cards", {"text": "first"}),
        ("review_summary", {"days": 7}), ("sql", {"sql": "select count(*) from cards"}),
    ]:
        result = rpc("tools/call", {"name": name, "arguments": arguments})
        assert not result.get("isError"), (name, result)
    error = rpc("tools/call", {"name": "sql", "arguments": {"sql": "select nope"}})
    assert error["isError"] and "no such column" in error["content"][0]["text"]


@pytest.mark.parametrize("header", ["", "Bearer wrong", "Basic test-token", "test-token"])
def test_token_is_required(setup, header):
    _, client, _ = setup
    headers = {"authorization": header}
    assert client.get("/sync", headers=headers).status_code == 401
    assert client.post("/sync", json={}, headers=headers).status_code == 401
    assert client.post("/mcp", json={}, headers=headers).status_code == 401


def test_each_key_has_its_own_data(tmp_path, monkeypatch, sync_endpoint):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("RUSUBAN_TOKEN", "one,two")
    accept = "application/json, text/event-stream"
    with TestClient(create_app(), base_url="http://127.0.0.1:8787") as client:
        for key, notes in (("one", 1), ("two", 2)):
            headers = {"authorization": f"Bearer {key}", "accept": accept}
            assert client.get("/sync", headers=headers).json() == {"bookmark": None}
            col = Device(tmp_path / f"{key}.anki2", sync_endpoint).col
            col.db.execute("update col set ls = scm")  # as if already synced
            for number in range(notes):
                note = col.new_note(col.models.by_name("Basic"))
                note.fields[0] = f"{key} {number}"
                col.add_note(note, 1)
            col.db.execute("update notes set usn = 0")
            col.db.execute("update cards set usn = 0")
            payload = export.read(col, None)
            assert client.post("/sync", json=payload, headers=headers).status_code == 200
        for key, notes in (("one", 1), ("two", 2)):
            headers = {"authorization": f"Bearer {key}", "accept": accept}
            body = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "sql", "arguments": {"sql": "select front from notes"}},
            }
            result = client.post("/mcp", json=body, headers=headers).json()["result"]
            text = json.dumps(result)
            assert text.count(f"{key} 0") and ("two 1" in text) == (notes == 2)
            assert ("one 0" in text) == (key == "one")
    assert len(list((tmp_path / "mirror").glob("*.db"))) == 2


def test_token_is_generated_once(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path / "mirror"))
    monkeypatch.delenv("RUSUBAN_TOKEN", raising=False)
    [token] = auth.load_tokens()
    assert len(token) >= 32
    assert auth.load_tokens() == [token]
    assert auth.token_path().stat().st_mode & 0o777 == 0o600
    auth.token_path().write_text(f"{token}\n\nsecond\n")
    assert auth.load_tokens() == [token, "second"]
    monkeypatch.setenv("RUSUBAN_TOKEN", "chosen, other")
    assert auth.load_tokens() == ["chosen", "other"]
