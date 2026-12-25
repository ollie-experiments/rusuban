"""Queued changes: proposing, reading back and resolving them."""

import pytest

from rusuban import changes, queries, server, store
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
    note = queries.get_notes([nid])
    assert "<front>\nfirst\n</front>" in note
    assert 'pending: {' in note and '"data":{"front":"proposed"}' in note
    [card] = queries.find_notes("first")["notes"]
    assert card["pending"][0]["note_id"] == nid
    assert queries.find_notes("proposed")["notes"] == []
    assert queries.overview()["pending_changes"] == 1


def test_get_note_shows_html(synced):
    desk, _ = synced
    assert "<b>loop</b>" in queries.get_notes([note_id(desk, "furosemide")])


def test_pending_new_notes_are_searchable(synced):
    changes.create_note("Basic", "med::renal", "<b>Spironolactone</b>")

    def found(text=None, **filters):
        return len(queries.find_notes(text, **filters)["pending_new_notes"])

    assert found() == found("spiron*") == found("*lactone") == 1
    assert found(deck="Med") == found(state="new", suspended=False) == 1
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
    assert "<front>\nfirst\n</front>" in queries.get_notes([note_id(desk)])
    with pytest.raises(ValueError, match="Sync from Anki"):
        changes.edit_note(note_id(desk), front="x")
    assert push(desk, client)["full"]
    assert changes.edit_note(note_id(desk), front="x")["revision"] == 1


def test_suspend(synced):
    desk, client = synced
    nid = note_id(desk)
    change = changes.suspend_note(nid)
    assert (change["kind"], changes.suspend_note(nid)["id"]) == ("suspend", change["id"])
    with pytest.raises(ValueError, match="discard"):
        changes.update_pending_change(change["id"], front="x")
    assert resolve(client, applied=[echo(change)]) == {"remaining": 0}


def test_opposite_suspension_replaces_a_stale_one(synced):
    desk, client = synced
    nid = note_id(desk)
    changes.suspend_note(nid)
    desk.col.sched.suspend_cards(desk.col.get_note(nid).card_ids())
    desk.sync()
    push(desk, client)
    with pytest.raises(ValueError, match="already suspended"):
        changes.suspend_note(nid)
    changes.unsuspend_note(nid)
    assert [c["kind"] for c in queued(client)] == ["unsuspend"]


def test_batch_title_labels_changes_without_revising_them(synced):
    desk, _ = synced
    nid = note_id(desk)
    suspend = changes.Suspend(action="suspend", note_id=nid)
    assert changes.batch_note([suspend], "Tidy up")[0]["title"] == "Tidy up"
    again = changes.batch_note([suspend], "Renamed")[0]
    assert (again["title"], again["revision"]) == ("Renamed", 1)
    # untitled writes keep it
    changes.suspend_note(nid)
    changes.batch_note([suspend], "  ")
    assert changes.list_pending_changes()["changes"][0]["title"] == "Renamed"


def test_old_queue_gains_a_title(synced):
    desk, _ = synced
    with store._open() as db:
        db.execute("alter table changes drop column title")
        db.execute("pragma user_version = 4")
    store.upgrade()
    assert changes.edit_note(note_id(desk), front="x")["title"] is None


def test_wait_answers_when_the_queue_changes(synced, monkeypatch):
    desk, client = synced
    monkeypatch.setattr(server, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(server, "WAIT_INTERVAL", 0.05)

    def wait(since=""):
        return client.get("/changes/wait", params={"since": since}).json()

    empty = wait()
    assert empty["ids"] == []
    assert wait(empty["version"]) == empty  # held until the timeout
    queued = changes.edit_note(note_id(desk), front="one")
    added = wait(empty["version"])
    assert added["ids"] == [queued["id"]]
    changes.edit_note(note_id(desk), front="two")
    assert wait(added["version"])["version"] != added["version"]  # a revision counts
    changes.discard_pending_change(queued["id"])
    assert wait(added["version"]) == empty


def test_long_titles_are_refused(synced):
    desk, _ = synced
    suspend = changes.Suspend(action="suspend", note_id=note_id(desk))
    with pytest.raises(ValueError, match="1 to 3 words"):
        changes.batch_note([suspend], "one two three four")
    assert changes.list_pending_changes()["total"] == 0
    assert changes.batch_note([suspend], " one  two three ")[0]["title"] == "one two three"
