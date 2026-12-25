"""Changes proposed by agents, queued until the user applies them in Anki.

Nothing here touches the mirrored tables: they only change when AnkiWeb does.
"""

import json
import time
from contextlib import closing
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from . import store

MAX_BATCH = 100
MAX_LISTED = 100
MAX_TITLE_WORDS = 3
# fields of an edit, and the column each one is compared against
COLUMNS = {"front": "front_html", "extra": "extra_html"}
# changes that only suspend or unsuspend a note, each with its opposite
SUSPENSION = {"suspend": "unsuspend", "unsuspend": "suspend"}


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Edit(_Item):
    action: Literal["edit"]
    note_id: int
    front: str | None = None
    extra: str | None = None


class Unsuspend(_Item):
    action: Literal["unsuspend"]
    note_id: int


class Suspend(_Item):
    action: Literal["suspend"]
    note_id: int


class Create(_Item):
    action: Literal["create"]
    notetype: str
    deck: str
    front: str
    extra: str = ""


Item = Annotated[Edit | Unsuspend | Suspend | Create, Field(discriminator="action")]


def edit_note(
    note_id: int,
    front: str | None = None,
    extra: str | None = None,
):
    with store.writing() as db:
        return _edit(db, note_id, {"front": front, "extra": extra})


def unsuspend_note(note_id: int):
    with store.writing() as db:
        return _unsuspend(db, note_id)


def suspend_note(note_id: int):
    with store.writing() as db:
        return _suspend(db, note_id)


def create_note(notetype: str, deck: str, front: str, extra: str = ""):
    with store.writing() as db:
        return _create(db, notetype, deck, front, extra)


def batch_note(changes: list[Item], title: str | None = None):
    if not 0 < len(changes) <= MAX_BATCH:
        raise ValueError(f"Send between 1 and {MAX_BATCH} changes")
    title = clean_title(title)
    results = []
    with store.writing() as db:
        for number, item in enumerate(changes, 1):
            values = item.model_dump(exclude={"action"})
            try:
                if item.action == "edit":
                    results.append(_edit(db, values.pop("note_id"), values))
                elif item.action == "unsuspend":
                    results.append(_unsuspend(db, **values))
                elif item.action == "suspend":
                    results.append(_suspend(db, **values))
                else:
                    results.append(_create(db, **values))
            except ValueError as error:
                raise ValueError(f"Change {number}: {error}. Nothing was queued.") from error
        if title:
            for result in results:
                # an edit that matches the note already queues nothing, so has no id
                if "id" in result:
                    _retitle(db, result, title)
    return results


def clean_title(title):
    """A trimmed batch title, or None if blank."""
    words = (title or "").split()
    if len(words) > MAX_TITLE_WORDS:
        raise ValueError(f"title must be 1 to {MAX_TITLE_WORDS} words, not {len(words)}")
    return " ".join(words) or None


def list_pending_changes(note_id: int | None = None, offset: int = 0):
    with closing(store.open_readonly()) as db:
        found = pending(db, note_id)
        start = max(offset, 0)
        return {"total": len(found), "changes": found[start : start + MAX_LISTED]}


def update_pending_change(
    change_id: int,
    front: str | None = None,
    extra: str | None = None,
    deck: str | None = None,
):
    sent = {"front": front, "extra": extra, "deck": deck}
    sent = {key: value for key, value in sent.items() if value is not None}
    if not sent:
        raise ValueError("Give at least one of front, extra or deck")
    with store.writing() as db:
        change = _get(db, change_id)
        if change is None:
            raise ValueError(f"No pending change with id {change_id}")
        if change["kind"] in SUSPENSION:
            raise ValueError(f"A queued {change['kind']} has nothing to update; discard it instead")
        if change["kind"] == "edit":
            if "deck" in sent:
                raise ValueError("deck can only be changed on a pending new note")
            return _edit(db, change["note_id"], sent)
        data = change["data"] | sent
        data = _new_note(db, **data)
        return _save(db, change, data, {})


def discard_pending_change(change_id: int):
    with store.writing() as db:
        if not db.execute("delete from changes where id = ?", (change_id,)).rowcount:
            raise ValueError(f"No pending change with id {change_id}")
    return {"discarded": change_id}


def pending(db, note_id=None):
    """Queued changes, oldest first, flagged if the mirror has moved on since."""
    where, args = ("", ()) if note_id is None else (" where note_id = ?", (note_id,))
    found = []
    for row in db.execute(f"select * from changes{where} order by id", args):
        change = _decode(row)
        change["stale"] = _is_stale(db, change)
        found.append(change)
    return found


def resolve(applied, rejected):
    """Drop changes the add-on has dealt with, unless an agent has revised them since."""
    with store.writing() as db:
        for done in rejected:
            db.execute(
                "delete from changes where id = ? and revision = ?",
                (done["id"], done["revision"]),
            )
        for done in applied:
            change = _get(db, done["id"])
            if change is None:
                continue
            if change["revision"] == done["revision"]:
                db.execute("delete from changes where id = ?", (change["id"],))
            else:
                _rebase(db, change, done)
        return {"remaining": db.execute("select count(*) from changes").fetchone()[0]}


def _rebase(db, change, done):
    """Keep what was revised after `done` was applied, as an edit on top of it."""
    applied, data = done["data"], change["data"]
    if change["kind"] in SUSPENSION:
        return
    note_id = change["note_id"] if change["kind"] == "edit" else done["note_id"]
    # a new note's deck and note type can no longer change
    data = {k: v for k, v in data.items() if k in COLUMNS and applied.get(k) != v}
    # fields first edited after the fetch keep their base
    base = {k: applied.get(k, change["base"].get(k)) for k in data}
    if not data:
        db.execute("delete from changes where id = ?", (change["id"],))
        return
    db.execute("update changes set kind = 'edit', note_id = ? where id = ?", (note_id, change["id"]))
    _save(db, change | {"kind": "edit", "note_id": note_id}, data, base)


def _edit(db, note_id, sent, seen=None):
    """seen holds the values the proposal was made against, if not the note's current ones."""
    sent = {key: value for key, value in sent.items() if value is not None}
    if not sent:
        raise ValueError("Give at least one of front or extra")
    note = _note(db, note_id)
    if ("front" in sent or "extra" in sent) and not (note["front_html"] or note["extra_html"]):
        if note["front_html"] is None:
            raise ValueError("Sync from Anki once before editing notes")
        raise ValueError(f"Note {note_id} has no text fields that can be edited")
    change = _find(db, "edit", note_id)
    data = dict(change["data"]) if change else {}
    base = dict(change["base"]) if change else {}
    for key, value in sent.items():
        base.setdefault(key, (seen or {}).get(key, _current(note, key)))
        if value == base[key]:
            data.pop(key, None)
            del base[key]
        else:
            data[key] = value
    if not data:
        if change:
            db.execute("delete from changes where id = ?", (change["id"],))
        return {"note_id": note_id, "queued": False, "reason": "Same as the note already"}
    if change:
        return _save(db, change, data, base)
    return _add(db, "edit", note_id, data, base)


def _unsuspend(db, note_id):
    if not _suspended(db, note_id):
        raise ValueError(f"Note {note_id} isn't suspended")
    return _set_suspension(db, "unsuspend", note_id)


def _suspend(db, note_id):
    if _suspended(db, note_id):
        raise ValueError(f"Note {note_id} is already suspended")
    return _set_suspension(db, "suspend", note_id)


def _suspended(db, note_id):
    """A note is suspended only if all of its cards are."""
    _note(db, note_id)
    query = "select min(suspended) from cards where note_id = ?"
    return bool(db.execute(query, (note_id,)).fetchone()[0])


def _set_suspension(db, kind, note_id):
    # a queued opposite has been overtaken by a sync, and would undo this one
    opposite = SUSPENSION[kind]
    db.execute("delete from changes where kind = ? and note_id = ?", (opposite, note_id))
    return _find(db, kind, note_id) or _add(db, kind, note_id, {}, {})


def _create(db, notetype, deck, front, extra):
    return _add(db, "create", None, _new_note(db, notetype, deck, front, extra), {})


def _new_note(db, notetype, deck, front, extra):
    """Check a new note, giving its deck and note type their real names."""
    if not front.strip():
        raise ValueError("front can't be empty")
    return {
        "notetype": _named(db, "notetypes", "note type", notetype),
        "deck": _named(db, "decks", "deck", deck),
        "front": front,
        "extra": extra,
    }


def _named(db, table, what, name):
    names = [row[0] for row in db.execute(f"select name from {table} order by name")]
    for found in names:
        if store.fold(found) == store.fold(name):
            return found
    raise ValueError(f"No {what} called {name!r}. Use one of: {', '.join(names)}")


def _note(db, note_id):
    note = db.execute("select * from notes where id = ?", (note_id,)).fetchone()
    if note is None:
        raise ValueError(f"No note with id {note_id}")
    return note


def _current(note, key):
    return note[COLUMNS[key]]


def _is_stale(db, change):
    if change["kind"] == "create":
        return False
    note = db.execute("select * from notes where id = ?", (change["note_id"],)).fetchone()
    if note is None:
        return True
    return any(_current(note, key) != value for key, value in change["base"].items())


def _decode(row):
    change = dict(row)
    change["data"] = json.loads(change["data"])
    change["base"] = json.loads(change["base"])
    return change


def _get(db, change_id):
    row = db.execute("select * from changes where id = ?", (change_id,)).fetchone()
    return _decode(row) if row else None


def _retitle(db, change, title):
    """A title is only a label, so it doesn't count as a revision."""
    db.execute("update changes set title = ? where id = ?", (title, change["id"]))
    change["title"] = title


def _explain(db, change, reason):
    """Like a title, a reason is for the user, so it doesn't count as a revision."""
    db.execute("update changes set reason = ? where id = ?", (reason, change["id"]))
    change["reason"] = reason


def _find(db, kind, note_id):
    query = "select * from changes where kind = ? and note_id = ?"
    row = db.execute(query, (kind, note_id)).fetchone()
    return _decode(row) if row else None


def _add(db, kind, note_id, data, base):
    now = time.time()
    added = db.execute(
        "insert into changes (revision, kind, note_id, data, base, created_at, updated_at)"
        " values (1, ?, ?, ?, ?, ?, ?)",
        (kind, note_id, json.dumps(data), json.dumps(base), now, now),
    )
    return _get(db, added.lastrowid)


def _save(db, change, data, base):
    db.execute(
        "update changes set revision = revision + 1, data = ?, base = ?, updated_at = ?"
        " where id = ?",
        (json.dumps(data), json.dumps(base), time.time(), change["id"]),
    )
    return _get(db, change["id"])
