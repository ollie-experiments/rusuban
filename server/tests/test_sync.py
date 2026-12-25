"""End to end: two collections, Anki's own sync server, the real Rusuban app."""

import gzip
import json
import re
import os
import socket
import subprocess
import sys
import time

import pytest
from anki.collection import Collection
from starlette.testclient import TestClient

import export
from rusuban import auth, changes, queries, store
from rusuban.server import create_app, main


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
        (i, m, store.plain(f), store.plain(e), f, e) for i, m, f, e in fresh["notes"]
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
    [card] = queries.find_notes(text="furosemide", deck="Med", include_details=True)["notes"]
    assert card["front"] == "{{c1::furosemide::drug}} is a loop diuretic"
    assert card["extra"] == "extra"
    assert 'type="Cloze"' in queries.get_notes([card["note_id"]])
    assert queries.overview()["notes"] == 2
    [day] = queries.review_summary()
    assert (day["reviews"], day["new_cards"], day["again"]) == (1, 1, 1)


def test_search_is_written_compactly(setup):
    desk, client, _ = setup
    note = desk.add("{{c1::renin}}<br>{{c2::angiotensin}}", "background", "Med::Renal", "Cloze")
    desk.add("Renin source", "kidney", "Med")
    desk.sync()
    push(desk, client)
    assert queries.search_notes("renin").splitlines()[:6] == [
        "2 notes (2 active, 0 suspended)",
        "",
        "## Med::Renal",
        str(note.id),
        "  {{c1::renin}}",
        "  {{c2::angiotensin}}",
    ]
    assert "  c1 state=new\n  c2 state=new\n\n## Med\n" in queries.search_notes("renin")
    assert "  extra: kidney" in queries.search_notes("renin")
    desk.col.sched.suspend_cards(desk.col.card_ids_of_note(note.id))
    desk.sync()
    push(desk, client)
    written = queries.search_notes("angiotensin")
    assert written.endswith(f"{note.id} [suspended]\n  {{{{c1::renin}}}}\n  {{{{c2::angiotensin}}}}")


def test_search_shows_review_history(setup):
    desk, client, _ = setup
    desk.review(1)
    desk.sync()
    push(desk, client)
    assert re.search(r"c1 state=\w+ again=1/1( stab=[\d.]+)?$", queries.search_notes(), re.M)


def test_get_notes(setup):
    desk, client, _ = setup
    desk.review(1)
    desk.sync()
    push(desk, client)
    first, second = sorted(desk.col.find_notes(""))
    written = queries.get_notes([first, 7, second, first])
    assert written.startswith(f'3 requested: 2 found, 1 not found\nnot found: 7\n\n<note id="{first}"')
    assert written.count("</note>") == 2 and 'status="unsuspended"' in written
    assert re.search(r"^c1 state=\w+ again=1/1 .*recent=1$", written, re.M)
    assert '"rating":1' not in written
    assert '"rating":1' in queries.get_notes([first, second], include_review_log=True)


def test_search_gives_one_entry_per_note(setup):
    desk, client, _ = setup
    note = desk.add("{{c1::renin}} then {{c2::angiotensin}}", "background", "Med::Renal", "Cloze")
    desk.sync()
    push(desk, client)
    [found] = queries.find_notes("renin")["notes"]
    assert "extra" not in found
    assert found["cards"] == [{"card": n, "state": "new"} for n in (1, 2)]
    # one unsuspended card makes the note unsuspended
    first, second = desk.col.card_ids_of_note(note.id)
    desk.col.sched.suspend_cards([first])
    desk.sync()
    push(desk, client)
    assert not queries.find_notes("renin")["notes"][0]["suspended"]
    assert queries.find_notes("renin", suspended=True)["notes"] == []
    with pytest.raises(ValueError, match="isn't suspended"):
        changes.unsuspend_note(note.id)
    desk.col.sched.suspend_cards([second])
    desk.sync()
    push(desk, client)
    assert queries.find_notes("renin", suspended=True)["notes"][0]["suspended"]
    assert changes.unsuspend_note(note.id)["kind"] == "unsuspend"
    [detailed] = queries.find_notes("renin", include_details=True)["notes"]
    assert detailed["extra"] == "background"
    assert all("new_position" in c and "stability" not in c for c in detailed["cards"])


@pytest.fixture
def searchable(setup):
    desk, client, _ = setup
    desk.add("Torsemide is a loop diuretic", "for heart failure", "Med::Renal::Drugs")
    desk.add("Adrenal crisis does not wait", "give hydrocortisone", "Med::Endo")
    desk.sync()
    push(desk, client)
    return desk, client


def found(text=None, **filters):
    """The first word of each matching note."""
    return sorted(c["front"].split()[0] for c in queries.find_notes(text, **filters)["notes"])


@pytest.mark.parametrize("text, expected", [
    ("loop diuretic", ["Torsemide", "{{c1::furosemide::drug}}"]),
    ("LOOP AND Diuretic", ["Torsemide", "{{c1::furosemide::drug}}"]),
    ("torsemide or adrenal", ["Adrenal", "Torsemide"]),
    ("loop NOT torsemide", ["{{c1::furosemide::drug}}"]),
    ("not loop", ["Adrenal", "first"]),
    ("(torsemide or adrenal) heart", ["Torsemide"]),
    ('"heart failure"', ["Torsemide"]),
    ('"failure heart"', []),
    ('"heart fail"*', ["Torsemide"]),
    ('"not"', ["Adrenal"]),
    ("TORS*", ["Torsemide"]),
    ("*Mide", ["Torsemide", "{{c1::furosemide::drug}}"]),
    ("*osem*", ["{{c1::furosemide::drug}}"]),
    ("*ren*", ["Adrenal"]),
    ("*zzz", []),
    ("not *zzz", ["Adrenal", "Torsemide", "first", "{{c1::furosemide::drug}}"]),
    ("renal", []),
    ("extra", []),  # nor is a cloze note's extra
    ("hydrocortisone", ["Adrenal"]),  # but a basic note's back is
    ("   ", ["Adrenal", "Torsemide", "first", "{{c1::furosemide::drug}}"]),
])
def test_text_search(searchable, text, expected):
    assert found(text) == expected


@pytest.mark.parametrize("text", [
    "fu*", "*de", "*de*", "a*cd", '*"loop diuretic"', '"open', "(loop", "loop)",
    "loop and", "or loop", "not", "->", "*",
])
def test_bad_searches_are_explained(searchable, text):
    with pytest.raises(ValueError):
        found(text)


def test_filters_ignore_case(searchable):
    assert found(deck="med::RENAL") == ["Torsemide", "{{c1::furosemide::drug}}"]
    assert found(deck="med::ren") == []
    assert len(found(state="New", order="Newest")) == 4
    for bad in ({"state": "old"}, {"order": "random"}):
        with pytest.raises(ValueError, match="Use one of"):
            found(**bad)


def test_search_index_follows_edits(searchable):
    desk, client = searchable
    note = desk.col.get_note(desk.col.find_notes("Torsemide")[0])
    note.fields[0] = "Bumetanide"
    desk.col.update_note(note)
    desk.sync()
    assert not push(desk, client)["full"]
    assert found("*tanide") == ["Bumetanide"]
    assert found("*orsem*") == []


def test_old_data_is_indexed_on_startup(searchable):
    with store._open() as db:
        db.execute("delete from word_suffixes")
        # as before tags were dropped
        db.execute("alter table notes add column tags text default 'old'")
        db.execute("create table note_tags (note_id integer, tag text)")
        db.execute("drop table notes_fts")  # as before: an index with its own copy
        db.execute("create virtual table notes_fts using fts5(front, extra, tags)")
        db.execute("pragma user_version = 0")
    store.upgrade()
    assert found("*semide") == ["Torsemide", "{{c1::furosemide::drug}}"]
    with store._open() as db:
        assert "tags" not in {row[1] for row in db.execute("pragma table_info(notes)")}


def test_too_many_results_are_refused(setup):
    desk, client, _ = setup
    for number in range(3000):
        desk.add(f"card{number}ending")
    desk.sync()
    push(desk, client)
    for text, total in ((None, 3002), ("*ending", 3000)):
        with pytest.raises(ValueError, match=f"^{total} notes match"):
            found(text)
    assert found("card7ending") == ["card7ending"]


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

    tools = rpc("tools/list", {})["tools"]
    read_only = {t["name"] for t in tools if t["annotations"]["readOnlyHint"]}
    assert read_only == {
        "overview", "list_decks", "search_notes",
        "get_notes", "review_summary", "list_pending_changes", "find_difficult_cards",
        "suggest_changes", "get_suggestion_status",
    }
    assert {tool["name"] for tool in tools} - read_only == {
        "edit_note", "unsuspend_note", "suspend_note", "create_note", "batch_note",
        "update_pending_change", "discard_pending_change", "send_suggestions",
        "reject_suggestions",
    }
    # without type hints every argument is advertised, and sent, as a string
    schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in tools}
    assert schemas["review_summary"]["days"]["type"] == "integer"
    assert schemas["get_notes"]["note_ids"]["items"]["type"] == "integer"
    assert {"type": "boolean"} in schemas["search_notes"]["suspended"]["anyOf"]
    for name, arguments in [
        ("overview", {}), ("list_decks", {}),
        ("search_notes", {"text": "first"}),
        ("review_summary", {"days": 7}),
    ]:
        result = rpc("tools/call", {"name": name, "arguments": arguments})
        assert not result.get("isError"), (name, result)
    note_id = desk.col.find_notes("first")[0]
    for name, arguments in [
        ("edit_note", {"note_id": note_id, "front": "new"}),
        ("create_note", {"notetype": "basic", "deck": "default", "front": "made"}),
        ("batch_note", {"changes": [
            {"action": "edit", "note_id": note_id, "extra": "more"},
            {"action": "create", "notetype": "Basic", "deck": "Default", "front": "two"},
        ]}),
        ("update_pending_change", {"change_id": 2, "front": "remade"}),
        ("discard_pending_change", {"change_id": 3}),
        ("list_pending_changes", {}),
    ]:
        result = rpc("tools/call", {"name": name, "arguments": arguments})
        assert not result.get("isError"), (name, result)
    error = rpc("tools/call", {"name": "unsuspend_note", "arguments": {"note_id": note_id}})
    assert error["isError"] and "isn't suspended" in error["content"][0]["text"]
    arguments = {"note_ids": list(range(21))}
    error = rpc("tools/call", {"name": "get_notes", "arguments": arguments})
    assert error["isError"] and "more than 20" in error["content"][0]["text"]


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
                "params": {"name": "search_notes", "arguments": {}},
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


def test_excluded_decks_stay_out(setup):
    desk, client, _ = setup
    renal = desk.col.decks.id("Med::Renal")
    excluded = [renal]

    def mirrored(table="notes", column="id"):
        with store.open_readonly() as db:
            return {r[0] for r in db.execute(f"select {column} from {table}")}

    def push_chosen():
        bookmark = client.get("/sync").json()["bookmark"]
        payload = export.read(desk.col, bookmark, excluded)
        response = client.post(
            "/sync",
            content=gzip.compress(json.dumps(payload).encode()),
            headers={"content-type": "application/json", "content-encoding": "gzip"},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def assert_matches_full_export():
        fresh = export.read(desk.col, None, excluded)
        for table in ("notes", "cards", "revlog", "decks"):
            assert mirrored(table) == {row[0] for row in fresh[table]}, table

    push(desk, client)
    everything = mirrored()
    result = push_chosen()  # changing the selection sends it all again
    assert result["full"]
    assert len(mirrored()) == len(everything) - 1
    assert renal not in mirrored("decks")
    assert_matches_full_export()

    moving = desk.add("moving")
    desk.review()
    desk.sync()
    assert not push_chosen()["full"]
    assert moving.id in mirrored()
    assert_matches_full_export()

    cards = [c.id for c in moving.cards()]
    desk.col.set_deck(cards, renal)
    desk.sync()
    assert not push_chosen()["full"]
    assert moving.id not in mirrored()
    assert not set(cards) & mirrored("revlog", "card_id")
    assert_matches_full_export()

    desk.col.set_deck(cards, desk.col.decks.id("Brand new"))
    desk.sync()
    assert not push_chosen()["full"]
    assert moving.id in mirrored()
    assert_matches_full_export()

    result = push_chosen()  # nothing changed
    assert not result["full"]
    assert not any(result["counts"]["notes"].values())
    assert not any(result["counts"]["revlog"].values())

    excluded = []
    assert push_chosen()["full"]
    assert mirrored() == everything | {moving.id}


def test_new_token_is_added_to_the_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path / "mirror"))
    monkeypatch.delenv("RUSUBAN_TOKEN", raising=False)
    main(["new-token"])
    first = capsys.readouterr().out.strip()
    auth.token_path().write_text(first)  # no trailing newline
    main(["new-token"])
    second = capsys.readouterr().out.strip()
    assert auth.load_tokens() == [first, second] and first != second
    assert auth.token_path().stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("RUSUBAN_TOKEN", "chosen")
    with pytest.raises(SystemExit, match="RUSUBAN_TOKEN is set"):
        main(["new-token"])
