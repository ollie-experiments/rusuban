"""Queued changes: proposing, reading back and resolving them."""

import pytest

from rusuban import changes, queries, store
from test_sync import push, setup, sync_endpoint  # noqa: F401  (fixtures)


@pytest.fixture
def synced(setup):
    desk, client, _ = setup
    push(desk, client)
    return desk, client


def note_id(desk, text="first"):
    return desk.col.find_notes(text)[0]


def resolve(client, **body):
    response = client.post("/changes/resolve", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def queued(client):
    return client.get("/changes").json()["changes"]


def echo(change, **extra):
    return {key: change[key] for key in ("id", "revision", "data")} | extra


def test_repeated_edits_merge_and_revert(synced):
    desk, _ = synced
    nid = note_id(desk)
    first = changes.edit_note(nid, front="one")
    second = changes.edit_note(nid, front="two", extra="more")
    assert (second["id"], second["revision"]) == (first["id"], 2)
    assert second["data"] == {"front": "two", "extra": "more"}
    assert second["base"] == {"front": "first", "extra": "back"}
    assert changes.edit_note(nid, front="first")["data"] == {"extra": "more"}
    assert not changes.edit_note(nid, extra="back")["queued"]
    assert changes.list_pending_changes()["total"] == 0


def test_reads_show_pending_but_keep_the_current_state(synced):
    desk, _ = synced
    nid = note_id(desk)
    changes.edit_note(nid, front="proposed")
    note = queries.get_note(nid)
    assert note["front"] == "first"
    assert note["pending"][0]["data"] == {"front": "proposed"}
    [card] = queries.search_notes("first")["notes"]
    assert card["pending"][0]["note_id"] == nid
    assert queries.search_notes("proposed")["notes"] == []
    assert queries.overview()["pending_changes"] == 1


def test_get_note_shows_html(synced):
    desk, _ = synced
    assert "<b>loop</b>" in queries.get_note(note_id(desk, "furosemide"))["front"]


def test_pending_new_notes_are_searchable(synced):
    changes.create_note("Basic", "med::renal", "<b>Spironolactone</b>", tags=["K::sparing"])

    def found(text=None, **filters):
        return len(queries.search_notes(text, **filters)["pending_new_notes"])

    assert found() == found("spiron*") == found("*lactone") == 1
    assert found(deck="Med") == found(tag="k") == found(state="new", suspended=False) == 1
    assert found("furosemide") == found(deck="Default") == found(suspended=True) == 0


def test_batch_is_all_or_nothing(synced):
    desk, _ = synced
    good = changes.Edit(action="edit", note_id=note_id(desk), front="x")
    bad = changes.Create(action="create", notetype="Basic", deck="Nowhere", front="y")
    with pytest.raises(ValueError, match="Change 2: No deck"):
        changes.batch_note([good, bad])
    assert changes.list_pending_changes()["total"] == 0


def test_bad_changes_are_refused(synced):
    desk, _ = synced
    nid = note_id(desk)
    for call, message in [
        (lambda: changes.edit_note(nid), "at least one"),
        (lambda: changes.edit_note(0, front="x"), "No note"),
        (lambda: changes.edit_note(nid, tags=["a b"]), "spaces"),
        (lambda: changes.unsuspend_note(nid), "isn't suspended"),
        (lambda: changes.create_note("Nope", "Default", "x"), "No note type"),
        (lambda: changes.create_note("Basic", "Default", " "), "empty"),
        (lambda: changes.update_pending_change(9, front="x"), "No pending"),
        (lambda: changes.discard_pending_change(9), "No pending"),
    ]:
        with pytest.raises(ValueError, match=message):
            call()


def test_queue_survives_a_full_sync_and_goes_stale(synced):
    desk, client = synced
    nid = note_id(desk)
    changes.edit_note(nid, front="proposed")
    note = desk.col.get_note(nid)
    note.fields[0] = "edited by the user"
    desk.col.update_note(note)
    desk.sync()
    payload = __import__("export").read(desk.col, None)
    assert client.post("/sync", json=payload).status_code == 200
    [change] = queued(client)
    assert change["stale"]


def test_resolve(synced):
    desk, client = synced
    edit = changes.edit_note(note_id(desk), front="one")
    new = changes.create_note("Basic", "Default", "made")
    assert resolve(client, applied=[echo(edit)], rejected=[echo(new)]) == {"remaining": 0}


def test_revision_after_fetch_is_kept(synced):
    desk, client = synced
    nid = note_id(desk)
    changes.edit_note(nid, front="one")
    changes.create_note("Basic", "Default", "made")
    edit, new = queued(client)
    changes.edit_note(nid, front="two", extra="more")
    changes.update_pending_change(new["id"], front="remade")

    resolve(client, rejected=[echo(new)])
    assert len(queued(client)) == 2
    resolve(client, applied=[echo(edit), echo(new, note_id=123)])
    edit, new = queued(client)
    assert edit["data"] == {"front": "two", "extra": "more"}
    assert edit["base"] == {"front": "one", "extra": "back"}
    assert (new["kind"], new["note_id"]) == ("edit", 123)
    assert (new["data"], new["base"]) == ({"front": "remade"}, {"front": "made"})


def test_resolve_needs_json_and_a_key(synced):
    _, client = synced
    assert client.post("/changes/resolve", content=b"{}").status_code == 415
    assert client.post("/changes/resolve", json={"applied": [{}]}).status_code == 400
    assert client.get("/changes", headers={"authorization": ""}).status_code == 401


def test_old_database_is_resynced(synced):
    desk, client = synced
    with store._open() as db:
        db.execute("alter table notes drop column front_html")
        db.execute("alter table notes drop column extra_html")
        db.execute("pragma user_version = 1")
    store.upgrade()
    assert client.get("/sync").json() == {"bookmark": None}
    assert queries.get_note(note_id(desk))["front"] == "first"
    with pytest.raises(ValueError, match="Sync from Anki"):
        changes.edit_note(note_id(desk), front="x")
    assert push(desk, client)["full"]
    assert changes.edit_note(note_id(desk), front="x")["revision"] == 1
