"""Read-only questions an agent can ask of the mirror."""

import sqlite3
import time
from contextlib import closing

from . import store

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


def _like(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _deck_filter(deck):
    """Matches a deck and all of its subdecks."""
    return (
        "c.deck_id in (select id from decks where name = ? or name like ? escape '\\')",
        [deck, _like(deck) + "::%"],
    )


def overview(profile=None):
    with closing(store.open_readonly(profile)) as db:
        meta = dict(db.execute("select key, value from meta"))
        totals = db.execute(
            "select count(*) as cards, coalesce(sum(suspended), 0) as suspended,"
            " coalesce(sum(state = 'new' and not suspended), 0) as new_unsuspended,"
            " coalesce(sum(due_date <= date('now', 'localtime') and not suspended), 0)"
            " as due_now from cards"
        ).fetchone()
        return {
            "profiles": store.profiles(),
            "minutes_since_sync": round((time.time() - float(meta["synced_at"])) / 60),
            "notes": db.execute("select count(*) from notes").fetchone()[0],
            **dict(totals),
        }


def list_decks(profile=None):
    with closing(store.open_readonly(profile)) as db:
        return _rows(
            db,
            "select d.name, d.new_per_day, d.reviews_per_day, d.desired_retention,"
            " count(c.id) as cards, coalesce(sum(c.suspended), 0) as suspended,"
            " coalesce(sum(c.state = 'new' and not c.suspended), 0) as new_unsuspended"
            " from decks d left join cards c on c.deck_id = d.id"
            " group by d.id order by d.name",
        )


def list_tags(prefix="", limit=100, profile=None):
    with closing(store.open_readonly(profile)) as db:
        counts = {}
        for row in db.execute(
            "select n.tags, count(*) as cards, sum(c.suspended) as suspended"
            " from cards c join notes n on n.id = c.note_id group by n.id"
        ):
            for tag in row["tags"].split():
                if tag.lower().startswith(prefix.lower()):
                    entry = counts.setdefault(tag, {"tag": tag, "cards": 0, "suspended": 0})
                    entry["cards"] += row["cards"]
                    entry["suspended"] += row["suspended"]
        return sorted(counts.values(), key=lambda e: -e["cards"])[:limit]


def search_cards(
    text=None, deck=None, tag=None, state=None, suspended=None,
    order="new_position", limit=30, profile=None,
):
    where, args = [], []
    if text:
        # quote each word so punctuation isn't read as FTS syntax
        query = " ".join('"' + word.replace('"', '""') + '"' for word in text.split())
        where.append("n.id in (select rowid from notes_fts where notes_fts match ?)")
        args.append(query)
    if deck:
        clause, extra = _deck_filter(deck)
        where.append(clause)
        args += extra
    if tag:
        where.append("(' ' || n.tags || ' ' like ? escape '\\' or ' ' || n.tags like ? escape '\\')")
        args += [f"% {_like(tag)} %", f"% {_like(tag)}::%"]
    if state:
        where.append("c.state = ?")
        args.append(state)
    if suspended is not None:
        where.append("c.suspended = ?")
        args.append(int(suspended))
    sql = CARD_SELECT + (" where " + " and ".join(where) if where else "")
    sql += f" order by {ORDERS[order]}, c.id limit ?"
    with closing(store.open_readonly(profile)) as db:
        return _rows(db, sql, [*args, max(1, min(limit, 200))])


def get_note(note_id, profile=None):
    with closing(store.open_readonly(profile)) as db:
        note = db.execute(
            "select n.*, t.name as notetype from notes n"
            " left join notetypes t on t.id = n.notetype_id where n.id = ?",
            (note_id,),
        ).fetchone()
        if note is None:
            raise ValueError(f"No note with id {note_id}")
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
        return dict(note) | {"cards": cards}


def review_summary(days=30, deck=None, profile=None):
    """Per-day review counts. Days roll over at the Anki rollover hour."""
    with closing(store.open_readonly(profile)) as db:
        rollover = int(
            db.execute("select value from meta where key = 'rollover'").fetchone()[0]
        )
        day = f"date(r.id / 1000 - {rollover * 3600}, 'unixepoch', 'localtime')"
        first = f"date('now', 'localtime', '-{rollover} hours', ?)"
        where, args = [f"{day} >= {first}", "r.rating > 0"], [f"-{max(days, 1) - 1} days"]
        if deck:
            clause, extra = _deck_filter(deck)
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


def run_sql(sql, limit=200, profile=None):
    with closing(store.open_readonly(profile)) as db:
        # the connection is read-only; also block reaching other files
        db.set_authorizer(
            lambda action, *_: sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_ATTACH
            else sqlite3.SQLITE_OK
        )
        deadline = time.monotonic() + 5
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        cursor = db.execute(sql)
        return [dict(row) for row in cursor.fetchmany(max(1, min(limit, 1000)))]
