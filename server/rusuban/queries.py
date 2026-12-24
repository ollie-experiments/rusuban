"""Read-only questions an agent can ask of the mirror."""

import sqlite3
import time
from contextlib import closing

from . import changes, search, store

# more results than this is an error, so that the agent narrows its search
MAX_RESULTS = 100

CARD_SELECT = """
select c.id as card_id, c.note_id, d.name as deck, c.state, c.suspended, c.flag,
       c.due_date, c.new_position, c.interval_days, c.reps, c.lapses,
       c.stability, c.difficulty, n.tags, n.front, n.extra
from cards c join notes n on n.id = c.note_id left join decks d on d.id = c.deck_id
"""
ORDERS = {
    "new_position": "c.new_position is null, c.new_position",
    "lapses": "c.lapses desc",
    "difficulty": "c.difficulty desc",
    "due": "c.due_date is null, c.due_date",
    "newest": "c.id desc",
}


def _rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def _choice(name, value, choices):
    if value.lower() not in choices:
        raise ValueError(f"Unknown {name} {value!r}. Use one of: {', '.join(choices)}")
    return value.lower()


def _deck_filter(db, deck):
    """Matches a deck and all of its subdecks, ignoring case."""
    wanted = store.fold(deck)
    ids = [
        row["id"]
        for row in db.execute("select id, name from decks")
        if (name := store.fold(row["name"])) == wanted or name.startswith(wanted + "::")
    ]
    return f"c.deck_id in ({','.join('?' * len(ids))})", ids


def overview():
    with closing(store.open_readonly()) as db:
        meta = dict(db.execute("select key, value from meta"))
        totals = db.execute(
            "select count(*) as cards, coalesce(sum(suspended), 0) as suspended,"
            " coalesce(sum(state = 'new' and not suspended), 0) as new_unsuspended,"
            " coalesce(sum(due_date <= date('now', 'localtime') and not suspended), 0)"
            " as due_now from cards"
        ).fetchone()
        return {
            "minutes_since_sync": round((time.time() - float(meta["synced_at"])) / 60),
            "notes": db.execute("select count(*) from notes").fetchone()[0],
            **dict(totals),
            "pending_changes": db.execute("select count(*) from changes").fetchone()[0],
        }


def list_decks():
    with closing(store.open_readonly()) as db:
        return _rows(
            db,
            "select d.name, d.new_per_day, d.reviews_per_day, d.desired_retention,"
            " count(c.id) as cards, coalesce(sum(c.suspended), 0) as suspended,"
            " coalesce(sum(c.state = 'new' and not c.suspended), 0) as new_unsuspended"
            " from decks d left join cards c on c.deck_id = d.id"
            " group by d.id order by d.name",
        )


def list_tags(prefix: str = ""):
    with closing(store.open_readonly()) as db:
        counts = {}
        for row in db.execute(
            "select n.tags, count(*) as cards, sum(c.suspended) as suspended"
            " from cards c join notes n on n.id = c.note_id group by n.id"
        ):
            for tag in row["tags"].split():
                if store.fold(tag).startswith(store.fold(prefix)):
                    entry = counts.setdefault(tag, {"tag": tag, "cards": 0, "suspended": 0})
                    entry["cards"] += row["cards"]
                    entry["suspended"] += row["suspended"]
        if len(counts) > MAX_RESULTS:
            raise ValueError(
                f"{len(counts)} tags match, more than {MAX_RESULTS}. Give a longer prefix."
            )
        return sorted(counts.values(), key=lambda e: -e["cards"])


def search_cards(
    text: str | None = None,
    deck: str | None = None,
    tag: str | None = None,
    state: str | None = None,
    suspended: bool | None = None,
    order: str = "new_position",
):
    order = _choice("order", order, tuple(ORDERS))
    if state:
        state = _choice("state", state, ("new", "learning", "review", "relearning"))
    filters = (text, deck, tag, state, suspended)
    count = "select count(*) from cards c join notes n on n.id = c.note_id"
    with closing(store.open_readonly()) as db:
        queued = changes.pending(db)
        condition, args = _where(db, *filters)
        total = db.execute(count + condition, args).fetchone()[0]
        new_notes = _matching_new(db, queued, filters)
        if total + len(new_notes) > MAX_RESULTS:
            raise ValueError(
                f"{total + len(new_notes)} cards match, more than {MAX_RESULTS}."
                " Make the search narrower: add words to text, or filter by deck, tag,"
                " state or suspended."
            )
        cards = _rows(db, CARD_SELECT + condition + f" order by {ORDERS[order]}, c.id", args)
    for card in cards:
        if found := [c for c in queued if c["note_id"] == card["note_id"]]:
            card["pending"] = found
    return {"cards": cards, "pending_new_notes": new_notes}


def _where(db, text, deck, tag, state, suspended):
    """The WHERE clause and arguments for search_cards' filters."""
    where, args = [], []
    if text and (found := search.condition(db, text)):
        where.append(found[0])
        args += found[1]
    if deck:
        clause, extra = _deck_filter(db, deck)
        where.append(clause)
        args += extra
    if tag:
        # ":;" is the first string after every "tag::..." subtag
        where.append(
            "n.id in (select note_id from note_tags"
            " where tag = ? or (tag >= ? and tag < ?))"
        )
        wanted = store.fold(tag)
        args += [wanted, wanted + "::", wanted + ":;"]
    if state:
        where.append("c.state = ?")
        args.append(state)
    if suspended is not None:
        where.append("c.suspended = ?")
        args.append(int(suspended))
    return " where " + " and ".join(where) if where else "", args


def _matching_new(db, queued, filters):
    """The queued new notes that would match, so agents don't propose them twice.

    They're searched like synced ones, as unsuspended new cards in a scratch database.
    """
    created = {c["id"]: c for c in queued if c["kind"] == "create"}
    if not created:
        return []
    with closing(sqlite3.connect(":memory:")) as scratch:
        scratch.row_factory = sqlite3.Row
        scratch.executescript(store.FTS_TABLE + ";" + store.SCHEMA)
        decks = {row["name"]: row["id"] for row in db.execute("select id, name from decks")}
        scratch.executemany(
            "insert into decks (id, name) values (?, ?)", [(i, n) for n, i in decks.items()]
        )
        notes = []
        for change_id, change in created.items():
            data = change["data"]
            tags = " ".join(data["tags"])
            front, extra = store.plain(data["front"]), store.plain(data["extra"])
            notes.append((change_id, front, extra, tags))
            scratch.execute(
                "insert into notes (id, tags, front, extra) values (?, ?, ?, ?)",
                (change_id, tags, front, extra),
            )
            scratch.execute(
                "insert into cards (id, note_id, deck_id, state, suspended)"
                " values (?, ?, ?, 'new', 0)",
                (change_id, change_id, decks.get(data["deck"])),
            )
        indexed = store._index_text(scratch, notes)
        store._index_tags(scratch, [(n[0], n[3]) for n in notes])
        store._index_words(scratch, [row[1:] for row in indexed])
        condition, args = _where(scratch, *filters)
        query = "select n.id from cards c join notes n on n.id = c.note_id"
        return [created[row[0]] for row in scratch.execute(query + condition, args)]


def get_note(note_id: int):
    with closing(store.open_readonly()) as db:
        note = db.execute(
            "select n.*, t.name as notetype from notes n"
            " left join notetypes t on t.id = n.notetype_id where n.id = ?",
            (note_id,),
        ).fetchone()
        if note is None:
            raise ValueError(f"No note with id {note_id}")
        note = dict(note)
        # the HTML is what an edit replaces; it's unset until the first sync since upgrading
        for field in ("front", "extra"):
            html = note.pop(f"{field}_html")
            if html is not None:
                note[field] = html
        cards = _rows(db, CARD_SELECT + " where c.note_id = ? order by c.ord", (note_id,))
        for card in cards:
            for key in ("note_id", "tags", "front", "extra"):
                del card[key]
            card["reviews"] = _rows(
                db,
                "select datetime(id / 1000, 'unixepoch', 'localtime') as time,"
                " rating, interval_days, kind from revlog where card_id = ? order by id",
                (card["card_id"],),
            )
        if queued := changes.pending(db, note_id):
            note["pending"] = queued
        return note | {"cards": cards}


def review_summary(days: int = 30, deck: str | None = None):
    """Per-day review counts. Days roll over at the Anki rollover hour."""
    with closing(store.open_readonly()) as db:
        rollover = int(
            db.execute("select value from meta where key = 'rollover'").fetchone()[0]
        )
        day = f"date(r.id / 1000 - {rollover * 3600}, 'unixepoch', 'localtime')"
        first = f"date('now', 'localtime', '-{rollover} hours', ?)"
        where, args = [f"{day} >= {first}", "r.rating > 0"], [f"-{max(days, 1) - 1} days"]
        if deck:
            clause, extra = _deck_filter(db, deck)
            where.append(f"r.card_id in (select c.id from cards c where {clause})")
            args += extra
        return _rows(
            db,
            f"select {day} as day, count(*) as reviews,"
            " count(distinct r.card_id) as cards,"
            " sum(not exists (select 1 from revlog p where p.card_id = r.card_id"
            "     and p.id < r.id and p.rating > 0)) as new_cards,"
            " sum(r.rating = 1) as again,"
            " round(avg(case when r.kind = 'review' then r.rating > 1 end), 3)"
            "     as review_retention"
            f" from revlog r where {' and '.join(where)} group by day order by day",
            args,
        )
