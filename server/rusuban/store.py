"""One SQLite database per API key."""

import hashlib
import html
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

SCHEMA = """
create table if not exists meta (key text primary key, value text);
create table if not exists notes (
    id integer primary key, notetype_id integer, tags text, front text, extra text);
create table if not exists cards (
    id integer primary key, note_id integer, deck_id integer, ord integer,
    state text, suspended integer, buried integer, flag integer,
    due_date text, new_position integer, interval_days integer,
    reps integer, lapses integer, stability real, difficulty real);
create table if not exists revlog (
    id integer primary key, card_id integer, rating integer,
    interval_days real, kind text);
create table if not exists decks (
    id integer primary key, name text, new_per_day integer,
    reviews_per_day integer, desired_retention real);
create table if not exists notetypes (id integer primary key, name text);
create virtual table if not exists notes_fts using fts5(front, extra, tags);
create index if not exists cards_note on cards (note_id);
create index if not exists cards_deck on cards (deck_id);
create index if not exists revlog_card on revlog (card_id);
"""


class Conflict(Exception):
    """A delta was built against a bookmark that is no longer current."""


def data_dir():
    default = Path.home() / "Library/Application Support/Rusuban"
    return Path(os.environ.get("RUSUBAN_DATA_DIR", default))


# whose data the current request is for
_account = ContextVar("account")


@contextmanager
def account_for(token):
    """Read and write the data belonging to this API key."""
    reset = _account.set(hashlib.sha256(token.encode()).hexdigest()[:32])
    try:
        yield
    finally:
        _account.reset(reset)


def path():
    return data_dir() / f"{_account.get()}.db"


def open_readonly():
    if not path().exists():
        raise ValueError("Nothing has been synced with this API key yet.")
    db = sqlite3.connect(path().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _open():
    data_dir().mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path(), timeout=30)
    db.execute("pragma journal_mode = wal")
    db.executescript(SCHEMA)
    return db


def bookmark():
    if not path().exists():
        return None
    with closing(_open()) as db:
        return _bookmark(db)


def _bookmark(db):
    meta = dict(db.execute("select key, value from meta"))
    if "usn" not in meta:
        return None
    return {key: int(meta[key]) for key in ("format", "scm", "usn")}


def plain(text):
    text = re.sub(r"\[sound:[^\]]*\]", "", text)
    text = re.sub(r"<img[^>]*>", " [image] ", text, flags=re.I)
    text = re.sub(r"<(style|script)\b.*?</\1>", "", text, flags=re.I | re.S)
    text = re.sub(r"<(br|/div|/p|/li|/tr|hr)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"</?[a-zA-Z!][^>]*>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def without_cloze(text):
    # repeat so that nested clozes are unwrapped from the inside out
    pattern = r"\{\{c\d+(?:,\d+)*::((?:(?!\{\{c\d).)*?)(?:::(?:(?!\{\{c\d|::).)*?)?\}\}"
    count = 1
    while count:
        text, count = re.subn(pattern, r"\1", text, flags=re.S)
    return text


def apply(payload):
    """Apply a full or delta payload in one transaction and return counts."""
    with closing(_open()) as db, db:
        db.execute("begin immediate")
        full = payload["full"]
        if not full and _bookmark(db) != payload["base"]:
            raise Conflict
        tables = ("notes", "cards", "revlog")
        before = {t: {r[0] for r in db.execute(f"select id from {t}")} for t in tables}
        if full:
            for table in (*tables, "notes_fts"):
                db.execute(f"delete from {table}")

        for table, ids in payload["deleted"].items():
            db.executemany(f"delete from {table} where id = ?", [(i,) for i in ids])
        db.executemany(
            "delete from notes_fts where rowid = ?",
            [(i,) for i in payload["deleted"]["notes"]],
        )

        notes = [
            (nid, mid, tags, plain(front), plain(extra))
            for nid, mid, tags, front, extra in payload["notes"]
        ]
        _upsert(db, "notes", notes)
        db.executemany("delete from notes_fts where rowid = ?", [(n[0],) for n in notes])
        db.executemany(
            "insert into notes_fts (rowid, front, extra, tags) values (?, ?, ?, ?)",
            [(n[0], without_cloze(n[3]), without_cloze(n[4]), n[2]) for n in notes],
        )
        _upsert(db, "cards", payload["cards"])
        _upsert(db, "revlog", payload["revlog"])
        for table in ("decks", "notetypes"):
            db.execute(f"delete from {table}")
            _upsert(db, table, payload[table])

        meta = payload["bookmark"] | {
            "rollover": payload["rollover"],
            "synced_at": time.time(),
        }
        db.executemany("insert or replace into meta values (?, ?)", meta.items())

        counts = {}
        for table in tables:
            after = {r[0] for r in db.execute(f"select id from {table}")}
            sent = {row[0] for row in payload[table]}
            counts[table] = {
                "added": len(after - before[table]),
                "updated": len(sent & before[table]),
                "deleted": len(before[table] - after),
            }
    return {"full": full, "counts": counts}


def _upsert(db, table, rows):
    if rows:
        marks = ",".join("?" * len(rows[0]))
        db.executemany(f"insert or replace into {table} values ({marks})", rows)
