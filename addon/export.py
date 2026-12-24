"""Reads what needs sending from a collection. No GUI or network code."""

import json
from datetime import date, datetime, timedelta

FORMAT = 1

# (front field, possible back fields), first match wins
FIELD_RULES = [
    ("Text", ["Extra", "Back Extra"]),
    ("Front", ["Back"]),
    ("FrontText", ["BackText"]),
    ("Simplified", ["Meaning"]),
]
REVIEW_KINDS = ["learn", "review", "relearn", "filtered", "manual", "rescheduled"]


def extract(names, values):
    fields = dict(zip(names, values))
    for front, backs in FIELD_RULES:
        back = next((b for b in backs if b in fields), None)
        # "Front" and friends only count as a pair; cloze "Text" can stand alone
        if front in fields and (back or front == "Text"):
            return fields[front], fields.get(back, "")
    return "", ""


def is_settled(col):
    """True if everything local has reached AnkiWeb."""
    if col.schema_changed():
        return False
    return not any(
        col.db.scalar(f"select 1 from {table} where usn = -1 limit 1")
        for table in ("notes", "cards", "revlog", "graves")
    )


def read(col, bookmark):
    """Return the payload to send, or None if the collection isn't settled.

    bookmark is whatever the server saved last time, or None.
    """
    if not is_settled(col):
        return None
    scm, usn = col.db.first("select scm, usn from col")
    full = (
        not bookmark
        or bookmark.get("format") != FORMAT
        or bookmark.get("scm") != scm
        or bookmark.get("usn", 0) > usn
    )
    where, args = ("", ()) if full else (" where usn >= ?", (bookmark["usn"],))

    deleted = {"cards": [], "notes": []}
    if not full:
        for oid, kind in col.db.execute("select oid, type from graves" + where, *args):
            if kind in (0, 1):
                deleted["cards" if kind == 0 else "notes"].append(oid)

    notetypes = col.models.all()
    names = {m["id"]: [f["name"] for f in m["flds"]] for m in notetypes}
    notes = []
    for nid, mid, tags, flds in col.db.execute(
        "select id, mid, tags, flds from notes" + where, *args
    ):
        front, back = extract(names[mid], flds.split("\x1f"))
        notes.append([nid, mid, tags.strip(), front, back])

    return {
        "format": FORMAT,
        "full": full,
        "base": None if full else bookmark,
        "bookmark": {"format": FORMAT, "scm": scm, "usn": usn},
        "rollover": col.get_config("rollover", 4),
        "notes": notes,
        "cards": _cards(col, where, args),
        "revlog": [
            [rid, cid, ease, ivl if ivl >= 0 else -ivl / 86400, REVIEW_KINDS[kind]]
            for rid, cid, ease, ivl, kind in col.db.execute(
                "select id, cid, ease, ivl, type from revlog" + where, *args
            )
        ],
        "deleted": deleted,
        "decks": _decks(col),
        "notetypes": [[m["id"], m["name"]] for m in notetypes],
    }


def _cards(col, where, args):
    today = col.sched.today
    # the calendar date of the current Anki day, which rolls over after midnight
    today_date = datetime.fromtimestamp(col.sched.day_cutoff - 86400).date()
    rows = []
    for cid, nid, did, ord_, type_, queue, due, ivl, reps, lapses, flags, odue, odid, data in col.db.execute(
        "select id, nid, did, ord, type, queue, due, ivl, reps, lapses, flags,"
        " odue, odid, data from cards" + where,
        *args,
    ):
        if odid:  # in a filtered deck: report its home deck and real due date
            did, due = odid, odue or due
        state = ["new", "learning", "review", "relearning"][type_]
        due_date, position = None, None
        if state == "new":
            position = due
        elif due > 1_000_000_000:
            due_date = date.fromtimestamp(due).isoformat()
        else:
            due_date = (today_date + timedelta(days=due - today)).isoformat()
        memory = json.loads(data) if data else {}
        rows.append(
            [cid, nid, did, ord_, state, int(queue == -1), int(queue in (-2, -3)),
             flags & 7, due_date, position, max(ivl, 0), reps, lapses,
             memory.get("s"), memory.get("d")]
        )
    return rows


def _decks(col):
    rows = []
    for deck in col.decks.all():
        new = reviews = retention = None
        if not deck.get("dyn"):
            conf = col.decks.config_dict_for_deck_id(deck["id"])
            new = _first(deck.get("newLimit"), conf["new"]["perDay"])
            reviews = _first(deck.get("reviewLimit"), conf["rev"]["perDay"])
            retention = _first(deck.get("desiredRetention"), conf.get("desiredRetention"))
            if retention and retention > 1:
                retention /= 100
        rows.append([deck["id"], deck["name"], new, reviews, retention])
    return rows


def _first(*values):
    return next((v for v in values if v is not None), None)
