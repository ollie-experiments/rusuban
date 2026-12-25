"""Suggested changes, shown in an MCP App for the user to pick from.

Nothing is queued until the user sends the ones they ticked. Batches are saved with the synced
data, so the view can show which were sent, rejected or replaced, also after a restart.
"""

import json
import secrets
from contextlib import contextmanager

from mcp_types import CallToolResult, TextContent

from . import changes as queue, store

MAX_REMEMBERED = 100
NEW_SESSION = "new_session"
NOUNS = {"edit": "edit", "unsuspend": "unsuspend", "suspend": "suspend", "create": "new note"}


class _Reason:
    reason: str | None = None


class Edit(_Reason, queue.Edit):
    pass


class Unsuspend(_Reason, queue.Unsuspend):
    pass


class Suspend(_Reason, queue.Suspend):
    pass


class Create(_Reason, queue.Create):
    pass


Item = queue.Annotated[Edit | Unsuspend | Suspend | Create, queue.Field(discriminator="action")]


class _Undo(Exception):
    pass


def suggest_changes(
    changes: list[Item], session_id: str, title: str | None = None
) -> CallToolResult:
    items = _describe(changes)
    title = (title or "").strip() or None
    batch_id = secrets.token_urlsafe(9)
    if session_id == NEW_SESSION:
        session_id = secrets.token_urlsafe(6)
    elif not _known_session(session_id):
        raise ValueError(
            f"Unknown session_id. Use {NEW_SESSION!r} for the first call in a chat, then the"
            " session_id it returns."
        )
    # what to queue if sent, and the text the user was shown it replacing
    proposed = [
        {
            "change": change.model_dump(exclude={"reason"}),
            "old": item.get("old", {}),
            "reason": change.reason,
        }
        for change, item in zip(changes, items)
    ]
    _remember(batch_id, proposed, title, session_id)

    counts = []
    for action, noun in NOUNS.items():
        if n := sum(item["action"] == action for item in items):
            counts.append(f"{n} {noun}{'s' if n > 1 else ''}")
    lines = [_line(item) for item in items]
    text = "\n".join(
        [
            f"{len(items)} suggested: {', '.join(counts)}. Nothing is queued unless the user sends them.",
            f"session_id: {session_id} (pass it to later suggest_changes calls in this chat)",
        ]
        + lines
    )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={
            "batch_id": batch_id, "session_id": session_id, "title": title, "items": items,
        },
    )


def send_suggestions(batch_id: str, item_ids: list[int]):
    """Queue the chosen suggestions, all or none."""
    with _batch(batch_id) as (db, batch):
        if batch is None:
            raise ValueError("These suggestions have expired")
        if batch["replaced"]:
            raise ValueError("These suggestions have been replaced")
        if batch["rejected"]:
            raise ValueError("These suggestions have been rejected")
        if not item_ids or not set(item_ids) <= set(batch["ids"]):
            raise ValueError("Choose items from this batch")
        if batch["sent"] is None:  # a repeat call changes nothing
            if "changes" not in batch:  # saved by a version that couldn't queue
                raise ValueError("These suggestions have expired")
            batch["sent"] = [i for i in batch["ids"] if i in item_ids]
            for number in batch["sent"]:
                proposed = batch["changes"][number]
                result = _queue(db, proposed["change"], proposed["old"])
                if "id" not in result:  # the note already matches, so nothing was queued
                    continue
                if batch["title"]:
                    queue._retitle(db, result, batch["title"])
                if reason := proposed.get("reason"):  # absent from sets saved before reasons
                    queue._explain(db, result, reason)
        return _status(batch)


def reject_suggestions(batch_id: str):
    with _batch(batch_id) as (_, batch):
        if batch is None:  # forgotten, so there is nothing left to dismiss
            return {"status": "rejected"}
        if batch["sent"] is None and not batch["replaced"]:  # otherwise it's already settled
            batch["rejected"] = True
        return _status(batch)


def get_suggestion_status(batch_id: str):
    with _batch(batch_id) as (_, batch):
        if batch is None:
            raise ValueError("These suggestions have expired")
        return _status(batch)


def _queue(db, change, old):
    """Queue one suggestion, even if the note has changed since it was shown.

    An edit keeps the text the user saw as its base, so the conflict is left to be resolved
    when the change is applied.
    """
    action = change.pop("action")
    if action == "create":
        return queue._create(db, **change)
    note_id = change.pop("note_id")
    if action in queue.SUSPENSION:
        queue._note(db, note_id)  # a deleted note has nothing to queue against
        return queue._set_suspension(db, action, note_id)
    return queue._edit(db, note_id, change, seen=old)


def _known_session(session_id):
    with store.writing() as db:
        query = "select 1 from suggestions where json_extract(data, '$.session') = ?"
        return db.execute(query, (session_id,)).fetchone() is not None


def _remember(batch_id, proposed, title, session_id):
    batch = {
        "session": session_id, "ids": list(range(len(proposed))), "changes": proposed,
        "title": title, "sent": None, "rejected": False, "replaced": False,
    }
    with store.writing() as db:
        # a new set makes its chat's earlier open ones out of date
        db.execute(
            "update suggestions set data = json_set(data, '$.replaced', json('true'))"
            " where json_extract(data, '$.session') = ?"
            " and json_extract(data, '$.sent') is null and not json_extract(data, '$.rejected')",
            (session_id,),
        )
        db.execute("insert into suggestions values (?, ?)", (batch_id, json.dumps(batch)))
        db.execute(
            "delete from suggestions where rowid not in"
            " (select rowid from suggestions order by rowid desc limit ?)",
            (MAX_REMEMBERED,),
        )


@contextmanager
def _batch(batch_id):
    """The transaction and a saved batch, or None; changes to the batch are saved."""
    with store.writing() as db:
        row = db.execute("select data from suggestions where id = ?", (batch_id,)).fetchone()
        batch = json.loads(row["data"]) if row else None
        yield db, batch
        if batch:
            db.execute(
                "update suggestions set data = ? where id = ?", (json.dumps(batch), batch_id)
            )


def _status(batch):
    if batch["sent"] is not None:
        return {"status": "sent", "sent": batch["sent"]}
    if batch["rejected"]:
        return {"status": "rejected"}
    return {"status": "replaced" if batch["replaced"] else "open"}


def _describe(proposed):
    """Check the changes as batch_note would, and collect what the view shows."""
    if not 0 < len(proposed) <= queue.MAX_BATCH:
        raise ValueError(f"Send between 1 and {queue.MAX_BATCH} changes")
    items = []
    try:
        # rolled back at the end, so nothing is queued
        with store.writing() as db:
            seen = set()
            for number, change in enumerate(proposed):
                try:
                    if change.action != "create":
                        _check_combination(seen, change)
                    items.append({"id": number} | _item(db, change))
                except ValueError as error:
                    raise ValueError(f"Change {number + 1}: {error}") from error
            raise _Undo
    except _Undo:
        return items


def _check_combination(seen, change):
    """The view shows a note's changes as one card, so they have to make sense together."""
    note_id, action = change.note_id, change.action
    if (note_id, action) in seen:
        raise ValueError(f"Note {note_id} already has this action; send one item for it")
    if (note_id, queue.SUSPENSION.get(action)) in seen:
        raise ValueError(f"Note {note_id} can't be both suspended and unsuspended")
    seen.add((note_id, action))


def _item(db, change):
    values = change.model_dump(exclude={"action", "reason"})
    item = {"action": change.action, "reason": change.reason}
    if change.action != "create":
        item["note_id"] = change.note_id
    if change.action == "create":
        return item | queue._new_note(db, **values)
    if change.action == "unsuspend":
        queue._unsuspend(db, change.note_id)
    elif change.action == "suspend":
        queue._suspend(db, change.note_id)
    else:
        queue._edit(db, values.pop("note_id"), values)
    note = queue._note(db, change.note_id)
    deck = db.execute(
        "select name from decks where id in (select deck_id from cards where note_id = ?)",
        (change.note_id,),
    ).fetchone()
    item["deck"] = deck[0] if deck else ""
    if change.action in queue.SUSPENSION:
        return item | {"front": note["front_html"] or "", "extra": note["extra_html"] or ""}
    old = {}
    for key in queue.COLUMNS:
        value = getattr(change, key)
        if value is not None and value != queue._current(note, key):
            item[key] = value
            old[key] = queue._current(note, key)
    if not old:
        raise ValueError("Same as the note already")
    return item | {"old": old, "note_front": note["front_html"] or ""}


def _line(item):
    what = item.get("front") or item.get("extra")
    where = f" (note {item['note_id']})" if "note_id" in item else ""
    return f"- {NOUNS[item['action']]}{where}: {store.plain(what)[:80]}"
