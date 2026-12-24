"""Turns a search string into a SQL condition on notes, answered by the FTS5 index.

    query := all ("or" all)*
    all   := one (["and"] one)*
    one   := "not" one | "(" query ")" | term
    term  := word | word* | *word | *word* | "a phrase" | "a phrase"*

Operators work in any case; quote them to search for the words themselves.
"""

import re
import sqlite3
from contextlib import closing

TOKEN = re.compile(r'\s*(?:([()])|(\*?)"([^"]*)"(\*?)|([^\s()"]+))')
OPERATORS = ("and", "or", "not")
MAX_TOKENS = 100
MIN_WILDCARD = 3


def condition(db, text):
    """Return (sql, args) to filter `n.id`, or None if there is nothing to search for."""
    with closing(sqlite3.connect(":memory:")) as scratch:
        scratch.execute("create virtual table words using fts5(text)")
        scratch.execute("create virtual table vocab using fts5vocab(words, instance)")
        parser = _Parser(db, scratch, text)
        if not parser.tokens:
            return None
        sql = parser.query()
        if parser.tokens:
            raise ValueError("Unmatched ) in search")
        return sql, parser.args


class _Parser:
    def __init__(self, db, scratch, text):
        self.db, self.scratch, self.args = db, scratch, []
        self.tokens = self._split(text.rstrip())
        if len(self.tokens) > MAX_TOKENS:
            raise ValueError(f"Search is too long (more than {MAX_TOKENS} words and symbols)")

    def _split(self, text):
        """A list of operators, brackets and ("term", text, quoted) tuples."""
        tokens, position = [], 0
        while position < len(text):
            found = TOKEN.match(text, position)
            if not found:
                raise ValueError('Unmatched " in search')
            position = found.end()
            bracket, before, phrase, after, word = found.groups()
            if bracket:
                tokens.append(bracket)
            elif word is None:
                tokens.append(("term", before + phrase + after, True))
            elif word.lower() in OPERATORS:
                tokens.append(word.lower())
            else:
                tokens.append(("term", word, False))
        return tokens

    def _take(self, *wanted):
        if self.tokens and self.tokens[0] in wanted:
            return self.tokens.pop(0)
        return None

    def query(self):
        parts = [self._all()]
        while self._take("or"):
            parts.append(self._all())
        return "(" + " or ".join(parts) + ")"

    def _all(self):
        parts = [self._one()]
        while self.tokens and self.tokens[0] not in ("or", ")"):
            self._take("and")
            parts.append(self._one())
        return " and ".join(parts)

    def _one(self):
        token = self.tokens.pop(0) if self.tokens else None
        if token == "not":
            return "not " + self._one()
        if token == "(":
            sql = self.query()
            if not self._take(")"):
                raise ValueError("Unmatched ( in search")
            return sql
        if not isinstance(token, tuple):
            raise ValueError(
                "Search is missing a word next to and, or, not or a bracket."
                ' To search for one of those words, quote it, e.g. "not"'
            )
        return self._term(*token[1:])

    def _words(self, text):
        """Split and fold text exactly as the index does."""
        self.scratch.execute("delete from words")
        self.scratch.execute("insert into words values (?)", (text,))
        return [r[0] for r in self.scratch.execute("select term from vocab order by offset")]

    def _term(self, text, quoted):
        start, end = text.startswith("*"), text.endswith("*")
        body = text[start : len(text) - end]
        if "*" in body:
            raise ValueError(f"{text!r}: * only works at the start or end of a word")
        words = self._words(body)
        if not words:
            raise ValueError(f"{text!r} has no letters or numbers to search for")
        if (start or end) and len(words[-1]) < MIN_WILDCARD:
            raise ValueError(f"{text!r}: a word with * needs at least {MIN_WILDCARD} characters")
        if not start:
            return self._match(f'"{body}"' + ("*" if end else ""))
        if quoted or len(words) > 1:
            raise ValueError(f"{text!r}: a leading * only works on a single word, not a phrase")
        # look up which indexed words end with (or contain) this one, then match those
        if end:
            where, args = "suffix >= ? and suffix < ?", (words[0], words[0] + "\U0010ffff")
        else:
            where, args = "suffix = ?", (words[0],)
        found = self.db.execute(f"select distinct word from word_suffixes where {where}", args)
        match = " OR ".join(f'"{row[0]}"' for row in found)
        return self._match(match) if match else "0"

    def _match(self, match):
        self.args.append(match)
        return "n.id in (select rowid from notes_fts where notes_fts match ?)"
