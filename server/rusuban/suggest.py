"""Suggested changes, shown in an MCP App for the user to pick from.

A demo of the UI for now: nothing is ever queued. Batches are only kept in memory, so the
view can show which were sent or replaced, and are forgotten on restart.
"""

import secrets

from mcp_types import CallToolResult, TextContent

from . import changes as queue, store

MAX_REMEMBERED = 100
NOUNS = {"edit": "edit", "unsuspend": "unsuspend", "create": "new note"}
_batches = {}


class _Reason:
    reason: str | None = None


class Edit(_Reason, queue.Edit):
    pass


class Unsuspend(_Reason, queue.Unsuspend):
    pass


class Create(_Reason, queue.Create):
    pass


Item = queue.Annotated[Edit | Unsuspend | Create, queue.Field(discriminator="action")]


class _Undo(Exception):
    pass


def suggest_changes(changes: list[Item], replaces: str | None = None) -> CallToolResult:
    items = _describe(changes)
    batch_id = secrets.token_urlsafe(9)
    if replaces in _batches and _batches[replaces]["sent"] is None:
        _batches[replaces]["replaced"] = True
    _batches[batch_id] = {
        "account": store.path(),
        "ids": [item["id"] for item in items],
        "sent": None,
        "replaced": False,
    }
    while len(_batches) > MAX_REMEMBERED:
        del _batches[next(iter(_batches))]

    counts = []
    for action, noun in NOUNS.items():
        if n := sum(item["action"] == action for item in items):
            counts.append(f"{n} {noun}{'s' if n > 1 else ''}")
    lines = [_line(item) for item in items]
    text = "\n".join(
        [f"{len(items)} suggested: {', '.join(counts)} (batch_id {batch_id}). Nothing is queued."]
        + lines
    )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"batch_id": batch_id, "items": items},
    )


def send_suggestions(batch_id: str, item_ids: list[int]):
    """Records the choice for the view; deliberately queues nothing."""
    batch = _batch(batch_id)
    if batch["replaced"]:
        raise ValueError("These suggestions have been replaced")
    if not item_ids or not set(item_ids) <= set(batch["ids"]):
        raise ValueError("Choose items from this batch")
    if batch["sent"] is None:  # a repeat call changes nothing
        batch["sent"] = [i for i in batch["ids"] if i in item_ids]
    return _status(batch)


def get_suggestion_status(batch_id: str):
    return _status(_batch(batch_id))


def _batch(batch_id):
    batch = _batches.get(batch_id)
    if batch is None or batch["account"] != store.path():
        raise ValueError("These suggestions have expired")
    return batch


def _status(batch):
    if batch["sent"] is not None:
        return {"status": "sent", "sent": batch["sent"]}
    return {"status": "replaced" if batch["replaced"] else "open"}


def _describe(proposed):
    """Check the changes as batch_note would, and collect what the view shows."""
    if not 0 < len(proposed) <= queue.MAX_BATCH:
        raise ValueError(f"Send between 1 and {queue.MAX_BATCH} changes")
    items = []
    try:
        # rolled back at the end, so nothing is queued
        with store.writing() as db:
            for number, change in enumerate(proposed):
                try:
                    items.append({"id": number} | _item(db, change))
                except ValueError as error:
                    raise ValueError(f"Change {number + 1}: {error}") from error
            raise _Undo
    except _Undo:
        return items


def _item(db, change):
    values = change.model_dump(exclude={"action", "reason"})
    item = {"action": change.action, "reason": change.reason}
    if change.action != "create":
        item["note_id"] = change.note_id
    if change.action == "create":
        return item | queue._new_note(db, **values)
    if change.action == "unsuspend":
        queue._unsuspend(db, change.note_id)
    else:
        queue._edit(db, values.pop("note_id"), values)
    note = queue._note(db, change.note_id)
    deck = db.execute(
        "select name from decks where id in (select deck_id from cards where note_id = ?)",
        (change.note_id,),
    ).fetchone()
    item["deck"] = deck[0] if deck else ""
    if change.action == "unsuspend":
        return item | {"front": note["front_html"] or "", "extra": note["extra_html"] or ""}
    old = {}
    for key in queue.COLUMNS:
        value = getattr(change, key)
        if value is not None and value != queue._current(note, key):
            item[key] = value
            old[key] = queue._current(note, key)
    if not old:
        raise ValueError("Same as the note already")
    return item | {"old": old}


def _line(item):
    what = item.get("front") or item.get("extra") or " ".join(item.get("tags", []))
    where = f" (note {item['note_id']})" if "note_id" in item else ""
    return f"- {NOUNS[item['action']]}{where}: {store.plain(what)[:80]}"
