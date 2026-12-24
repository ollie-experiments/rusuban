"""One SQLite database per API key."""

import hashlib
import html
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

# contentless: the text is already in `notes`, so the index keeps no copy of it
FTS_TABLE = """create virtual table if not exists notes_fts using fts5(
    front, extra, tags, content='', contentless_delete=1)"""

SCHEMA = """
create table if not exists meta (key text primary key, value text);
create table if not exists notes (
    id integer primary key, notetype_id integer, tags text, front text, extra text,
    front_html text, extra_html text);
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
-- one row per tag, case-folded
create table if not exists note_tags (note_id integer, tag text);
create index if not exists note_tags_tag on note_tags (tag);
create index if not exists note_tags_note on note_tags (note_id);
-- every ending of every indexed word, for *word and *word* searches
create table if not exists word_suffixes (
    suffix text, word text, primary key (suffix, word)) without rowid;
create index if not exists cards_note on cards (note_id);
create index if not exists cards_deck on cards (deck_id);
create index if not exists revlog_card on revlog (card_id);
-- proposals from agents, waiting for the user; syncing never touches them
create table if not exists changes (
    id integer primary key autoincrement, revision integer, kind text, note_id integer,
    data text, base text, created_at real, updated_at real);
-- sets shown by suggest_changes, so that their views outlive a restart
create table if not exists suggestions (id text primary key, data text);
"""
# bump when tables need altering, or those derived from notes rebuilding
INDEX_VERSION = 2
# suffix lookups need at least this many characters, and skip junk such as base64
SUFFIX_MIN, WORD_MAX = 3, 100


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
    db.executescript(FTS_TABLE + ";" + SCHEMA)
    _upgrade(db)
    return db


@contextmanager
def writing():
    """One write transaction on synced data."""
    if not path().exists():
        raise ValueError("Nothing has been synced with this API key yet.")
    with closing(_open()) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("begin immediate")
        yield db


def upgrade():
    """Bring data synced by an older version up to date."""
    if path().exists():
        _open().close()


def _version(db):
    return db.execute("pragma user_version").fetchone()[0]


def _upgrade(db):
    if _version(db) >= INDEX_VERSION:
        return
    rebuilt = False
    with db:
        db.execute("begin immediate")
        if _version(db) < INDEX_VERSION:
            rebuilt = True
            columns = {row[1] for row in db.execute("pragma table_info(notes)")}
            if "front_html" not in columns:
                db.execute("alter table notes add column front_html text")
                db.execute("alter table notes add column extra_html text")
                # without a bookmark, the next sync sends everything, HTML included
                db.execute("delete from meta where key = 'usn'")
            notes = db.execute("select id, tags, front, extra from notes").fetchall()
            db.execute("drop table notes_fts")
            db.execute(FTS_TABLE)
            _index_text(db, [(nid, front, extra, tags) for nid, tags, front, extra in notes])
            db.execute("delete from note_tags")
            db.execute("delete from word_suffixes")
            _index_tags(db, [(nid, tags) for nid, tags, _, _ in notes])
            _index_words(db)
            db.execute(f"pragma user_version = {INDEX_VERSION}")
    if rebuilt:
        db.execute("vacuum")  # give back the space the old index used


def fold(text):
    """For case-insensitive comparison of deck names and tags."""
    return unicodedata.normalize("NFC", text).casefold()


def _index_text(db, notes):
    """Index (id, front, extra, tags) rows, without cloze markup."""
    rows = [(nid, without_cloze(f), without_cloze(e), tags) for nid, f, e, tags in notes]
    db.executemany(
        "insert into notes_fts (rowid, front, extra, tags) values (?, ?, ?, ?)", rows
    )
    return rows


def _index_tags(db, notes):
    db.executemany(
        "insert into note_tags values (?, ?)",
        [(nid, fold(tag)) for nid, tags in notes for tag in tags.split()],
    )


def _index_words(db, notes=None):
    """Add the suffixes of new words: those in `notes`, or in the whole index.

    `notes` holds (front, extra, tags) rows. They go through a temporary FTS5 table
    so that words are split exactly as the search index splits them.
    """
    if notes is None:
        db.execute("create virtual table temp.vocab using fts5vocab(main, notes_fts, row)")
    else:
        db.execute("create virtual table temp.changed using fts5(front, extra, tags)")
        db.executemany("insert into temp.changed values (?, ?, ?)", notes)
        db.execute("create virtual table temp.vocab using fts5vocab(temp, changed, row)")
    for (word,) in db.execute("select term from temp.vocab").fetchall():
        if not SUFFIX_MIN <= len(word) <= WORD_MAX:
            continue
        known = "select 1 from word_suffixes where suffix = ? and word = ?"
        if db.execute(known, (word, word)).fetchone():
            continue
        db.executemany(
            "insert or ignore into word_suffixes values (?, ?)",
            [(word[i:], word) for i in range(len(word) - SUFFIX_MIN + 1)],
        )
    db.execute("drop table temp.vocab")
    if notes is not None:
        db.execute("drop table temp.changed")


def bookmark():
    if not path().exists():
        return None
    with closing(_open()) as db:
        return _bookmark(db)


def _bookmark(db):
    meta = dict(db.execute("select key, value from meta"))
    if "usn" not in meta:
        return None
    keys = ("format", "scm", "usn", "selection")
    return {key: int(meta[key]) for key in keys if key in meta}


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
        notes = [
            (nid, mid, tags, plain(front), plain(extra), front, extra)
            for nid, mid, tags, front, extra in payload["notes"]
        ]
        # A delta may resend notes and reviews as they were, which aren't updates
        unchanged = dict.fromkeys(tables, 0)
        if not full:
            for table, rows in (("notes", notes), ("revlog", payload["revlog"])):
                query = f"select * from {table} where id = ?"
                unchanged[table] = sum(
                    db.execute(query, (row[0],)).fetchone() == tuple(row) for row in rows
                )
        if full:
            for table in (*tables, "notes_fts", "note_tags", "word_suffixes"):
                db.execute(f"delete from {table}")

        for table, ids in payload["deleted"].items():
            db.executemany(f"delete from {table} where id = ?", [(i,) for i in ids])
        db.executemany(
            "delete from notes_fts where rowid = ?",
            [(i,) for i in payload["deleted"]["notes"]],
        )
        db.executemany(
            "delete from note_tags where note_id = ?",
            [(i,) for i in payload["deleted"]["notes"]],
        )

        _upsert(db, "notes", notes)
        db.executemany("delete from notes_fts where rowid = ?", [(n[0],) for n in notes])
        indexed = _index_text(db, [(n[0], n[3], n[4], n[2]) for n in notes])
        db.executemany("delete from note_tags where note_id = ?", [(n[0],) for n in notes])
        _index_tags(db, [(n[0], n[2]) for n in notes])
        _index_words(db, None if full else [row[1:] for row in indexed])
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
                "updated": len(sent & before[table]) - unchanged[table],
                "deleted": len(before[table] - after),
            }
    return {"full": full, "counts": counts}


def _upsert(db, table, rows):
    if rows:
        marks = ",".join("?" * len(rows[0]))
        db.executemany(f"insert or replace into {table} values ({marks})", rows)
