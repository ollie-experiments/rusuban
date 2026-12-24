"""Read-only questions an agent can ask of the mirror."""

import html
import json
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta

from . import changes, search, store

# more results than this is an error, so that the agent narrows its search
MAX_RESULTS = 100
MAX_NOTES = 20
# how many of a card's latest ratings get_notes lists
RECENT_RATINGS = 5

# `card` is the card's number within its note, which for cloze notes is N in {{cN::
CARD_SELECT = """
select c.note_id, c.ord + 1 as card, c.id as card_id, d.name as deck, c.state, c.suspended,
       c.flag, c.due_date, c.new_position, c.interval_days, c.reps, c.lapses,
       c.stability, c.difficulty
from cards c left join decks d on d.id = c.deck_id
"""
# what a search says about each card without include_details
CARD_BASICS = ("card", "state", "again", "stability")
# true of a card if its note is suspended, meaning that all of the note's cards are
NOTE_SUSPENDED = "(select min(suspended) from cards where note_id = c.note_id)"
# a note sorts by whichever of its matching cards comes first
ORDERS = {
    "new_position": "min(c.new_position) is null, min(c.new_position)",
    "lapses": "max(c.lapses) desc",
    "difficulty": "max(c.difficulty) desc",
    "due": "min(c.due_date) is null, min(c.due_date)",
    "newest": "max(c.id) desc",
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
            "select count(*) as cards,"
            f" count(distinct case when {NOTE_SUSPENDED} then c.note_id end) as suspended,"
            " coalesce(sum(state = 'new' and not suspended), 0) as new_unsuspended,"
            " coalesce(sum(due_date <= date('now', 'localtime') and not suspended), 0)"
            " as due_now from cards c"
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
            " count(distinct c.note_id) as notes,"
            " count(c.id) as cards,"
            f" count(distinct case when {NOTE_SUSPENDED} then c.note_id end) as suspended,"
            " coalesce(sum(c.state = 'new' and not c.suspended), 0) as new_unsuspended"
            " from decks d left join cards c on c.deck_id = d.id"
            " group by d.id order by d.name",
        )


def search_notes(
    text: str | None = None,
    deck: str | None = None,
    state: str | None = None,
    suspended: bool | None = None,
    order: str = "new_position",
    include_details: bool = False,
) -> str:
    """find_notes, written out compactly for an agent."""
    results = find_notes(text, deck, state, suspended, order, include_details)
    return _written(results, include_details)


def find_notes(
    text: str | None = None,
    deck: str | None = None,
    state: str | None = None,
    suspended: bool | None = None,
    order: str = "new_position",
    include_details: bool = False,
):
    order = _choice("order", order, tuple(ORDERS))
    if state:
        state = _choice("state", state, ("new", "learning", "review", "relearning"))
    filters = (text, deck, state, suspended)
    tables = " from cards c join notes n on n.id = c.note_id"
    with closing(store.open_readonly()) as db:
        queued = changes.pending(db)
        condition, args = _where(db, *filters)
        total = db.execute("select count(distinct n.id)" + tables + condition, args).fetchone()[0]
        new_notes = _matching_new(db, queued, filters)
        if total + len(new_notes) > MAX_RESULTS:
            raise ValueError(
                f"{total + len(new_notes)} notes match, more than {MAX_RESULTS}."
                " Make the search narrower: add words to text, or filter by deck,"
                " state or suspended."
            )
        found = db.execute(
            "select n.id, n.front, n.extra" + tables + condition
            + f" group by n.id order by {ORDERS[order]}, n.id",
            args,
        ).fetchall()
        notes = [_found(db, row, include_details) for row in found]
    for note in notes:
        if waiting := [c for c in queued if c["note_id"] == note["note_id"]]:
            note["pending"] = waiting
    return {"notes": notes, "pending_new_notes": new_notes}


def _found(db, row, include_details):
    """One search result: the note, with all of its cards."""
    cards = _rows(db, CARD_SELECT + " where c.note_id = ? order by c.ord", (row["id"],))
    for card in cards:
        ratings = "select count(*), sum(rating = 1) from revlog where card_id = ? and rating > 0"
        answered, agains = db.execute(ratings, (card["card_id"],)).fetchone()
        card["again"] = f"{agains}/{answered}" if answered else None
    note = {"note_id": row["id"], "suspended": all(card["suspended"] for card in cards)}
    decks = {card["deck"] for card in cards}
    if len(decks) == 1:
        note["deck"] = decks.pop()
    note["front"] = row["front"]
    # a cloze note's extra is background; on other notes it's the answer
    if row["extra"] and (include_details or not store.CLOZE.search(row["front"])):
        note["extra"] = row["extra"]
    # "deck" stays on the cards only when the note's cards are in different decks
    skip = {"note_id", "suspended"} | ({"deck"} if "deck" in note else set())
    keys = cards[0].keys() if include_details else (*CARD_BASICS, "deck")
    note["cards"] = [
        {k: card[k] for k in keys if k not in skip and card[k] is not None}
        # only worth saying when the rest of the note isn't
        | ({"suspended": True} if card["suspended"] and not note["suspended"] else {})
        for card in cards
    ]
    return note


def _written(results, include_details):
    """Notes as text, under a heading for each deck in the order they first appear."""
    notes, new_notes = results["notes"], results["pending_new_notes"]
    suspended = sum(note["suspended"] for note in notes)
    count = f"{len(notes)} note{'' if len(notes) == 1 else 's'}"
    lines = [f"{count} ({len(notes) - suspended} active, {suspended} suspended)"]
    decks = {}
    for note in notes:
        decks.setdefault(note.get("deck") or note["cards"][0].get("deck"), []).append(note)
    for deck, grouped in decks.items():
        lines += ["", f"## {deck}"]
        for note in grouped:
            lines.append(f"{note['note_id']}{' [suspended]' if note['suspended'] else ''}")
            lines.append(_indented(note["front"]))
            if "extra" in note:
                lines.append(_indented("extra: " + note["extra"]))
            # suspended notes aren't being studied, so their cards say little
            if include_details or not note["suspended"]:
                lines += [_indented(_card_line(card, deck)) for card in note["cards"]]
            lines += [f"  pending: {_json(change)}" for change in note.get("pending", [])]
    if new_notes:
        lines += ["", "## Pending new notes (queued, not yet in Anki)"]
        lines += [_json(change) for change in new_notes]
    return "\n".join(lines)


def _card_line(card, heading):
    words = [f"c{card['card']}"]
    for key, value in card.items():
        if key == "stability":
            words.append(f"stab={value:.1f}")
        elif key == "suspended":
            if value:
                words.append("suspended")
        elif key == "deck":
            if value != heading:
                words.append(f'deck="{value}"')
        elif key != "card":
            words.append(f"{key}={value}")
    return " ".join(words)


def _indented(text):
    return "  " + text.replace("\n", "\n  ")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _where(db, text, deck, state, suspended):
    """The WHERE clause and arguments for search_notes' filters."""
    where, args = [], []
    if text and (found := search.condition(db, text)):
        where.append(found[0])
        args += found[1]
    if deck:
        clause, extra = _deck_filter(db, deck)
        where.append(clause)
        args += extra
    if state:
        where.append("c.state = ?")
        args.append(state)
    if suspended is not None:
        where.append(f"{NOTE_SUSPENDED} = ?")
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
            front, extra = store.plain(data["front"]), store.plain(data["extra"])
            notes.append((change_id, front, extra))
            scratch.execute(
                "insert into notes (id, front, extra) values (?, ?, ?)",
                (change_id, front, extra),
            )
            scratch.execute(
                "insert into cards (id, note_id, deck_id, state, suspended)"
                " values (?, ?, ?, 'new', 0)",
                (change_id, change_id, decks.get(data["deck"])),
            )
        indexed = store._index_text(scratch, notes)
        store._index_words(scratch, [row[1:] for row in indexed])
        condition, args = _where(scratch, *filters)
        query = "select n.id from cards c join notes n on n.id = c.note_id"
        return [created[row[0]] for row in scratch.execute(query + condition, args)]


def get_notes(note_ids: list[int], include_review_log: bool = False) -> str:
    wanted = list(dict.fromkeys(note_ids))
    if len(wanted) > MAX_NOTES:
        raise ValueError(f"{len(wanted)} notes asked for, more than {MAX_NOTES}. Ask in batches.")
    with closing(store.open_readonly()) as db:
        rollover = db.execute("select value from meta where key = 'rollover'").fetchone()[0]
        today = (datetime.now() - timedelta(hours=int(rollover))).date()
        found, missing = [], []
        for note_id in wanted:
            if written := _written_note(db, note_id, today, include_review_log):
                found.append(written)
            else:
                missing.append(str(note_id))
    summary = f"{len(wanted)} requested: {len(found)} found, {len(missing)} not found"
    if missing:
        summary += f"\nnot found: {', '.join(missing)}"
    return "\n\n".join([summary, *found])


def _written_note(db, note_id, today, include_review_log):
    """One note with its fields as HTML and its cards' scheduling, or None if there is none."""
    note = db.execute(
        "select n.*, t.name as notetype from notes n"
        " left join notetypes t on t.id = n.notetype_id where n.id = ?",
        (note_id,),
    ).fetchone()
    if note is None:
        return None
    cards = _rows(db, CARD_SELECT + " where c.note_id = ? order by c.ord", (note_id,))
    suspended = bool(cards) and all(card["suspended"] for card in cards)
    deck = cards[0]["deck"] if cards else None
    attributes = {
        "id": note_id,
        "type": note["notetype"],
        "status": "suspended" if suspended else "unsuspended",
        "deck": deck,
    }
    opening = " ".join(
        f'{key}="{html.escape(str(value))}"'
        for key, value in attributes.items()
        if value is not None
    )
    lines = [f"<note {opening}>"]
    # the HTML is what an edit replaces; it's unset until the first sync since upgrading
    front, extra = (
        note[field] if note[f"{field}_html"] is None else note[f"{field}_html"]
        for field in ("front", "extra")
    )
    lines += ["<front>", front, "</front>"]
    lines += ["<extra>", extra, "</extra>"] if extra else ["<extra></extra>"]
    lines.append("")
    for card in cards:
        reviews = _rows(
            db,
            "select datetime(id / 1000, 'unixepoch', 'localtime') as time,"
            " rating, interval_days, kind from revlog where card_id = ? order by id",
            (card["card_id"],),
        )
        lines.append(_scheduling(card, reviews, deck, suspended, today))
        if include_review_log:
            lines += [
                _json(r | {"interval_days": round(r["interval_days"], 4)}) for r in reviews
            ]
    lines += [f"pending: {_json(change)}" for change in changes.pending(db, note_id)]
    return "\n".join([*lines, "</note>"])


def _scheduling(card, reviews, deck, note_suspended, today):
    """A card's line in get_notes. Cards never reviewed have little more than a state."""
    ratings = [r["rating"] for r in reviews if r["rating"] > 0]
    words = [f"c{card['card']}", f"state={card['state']}"]
    if card["suspended"] and not note_suspended:
        words.append("suspended")
    if card["deck"] != deck:
        words.append(f'deck="{card["deck"]}"')
    if ratings:
        words.append(f"again={ratings.count(1)}/{len(ratings)}")
    if card["stability"] is not None:
        words.append(f"stab={card['stability']:.1f}")
    if card["difficulty"] is not None:
        words.append(f"diff={card['difficulty']:.1f}")
    if card["due_date"]:
        days = (date.fromisoformat(card["due_date"]) - today).days
        when = f"{-days}d overdue" if days < 0 else f"in {days}d" if days else "today"
        words.append(f"due={card['due_date']} ({when})")
    if ratings:
        words.append("recent=" + ",".join(map(str, ratings[-RECENT_RATINGS:])))
    return " ".join(words)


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
            " count(distinct (select note_id from cards where id = r.card_id)) as notes,"
            " count(distinct r.card_id) as cards,"
            " sum(not exists (select 1 from revlog p where p.card_id = r.card_id"
            "     and p.id < r.id and p.rating > 0)) as new_cards,"
            " sum(r.rating = 1) as again,"
            " round(avg(case when r.kind = 'review' then r.rating > 1 end), 3)"
            "     as review_retention"
            f" from revlog r where {' and '.join(where)} group by day order by day",
            args,
        )
