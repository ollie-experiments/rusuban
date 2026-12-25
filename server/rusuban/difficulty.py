"""Which decks and cards the user gets wrong, from the review log."""

import time
from contextlib import closing

from . import queries, store

# how many reviews at the overall Again rate are added to a deck's, or a card's, own
DECK_PRIOR, CARD_PRIOR = 50, 5
# review cards at this interval or longer are mature; all others are young
MATURE_DAYS = 21
FRONT_LENGTH = 150

# Per card, over the first answer of each Anki day: how many were of a card in review,
# and how many of those were Again. Manual reschedules have no rating. Filtered deck
# reviews are left out, as the mirror can't tell cramming from reviewing early.
# (SQLite takes `kind` and `rating` from the row that min(id) picks.)
REVIEWS = """
select card_id, count(*) as n, sum(rating = 1) as again from (
    select card_id, rating, kind, min(id),
           date(id / 1000 - :rollover, 'unixepoch', 'localtime') as day
    from revlog where rating > 0 and kind != 'filtered' group by card_id, day
) where kind = 'review' and day >= :first group by card_id
"""


def score(again, n, p, prior):
    """The Again rate, pulled towards the overall rate p when there are few reviews."""
    return (again + prior * p) / (n + prior)


def find_difficult_cards(
    decks: list[str] | None = None,
    days: int = 90,
    min_cards: int = 30,
    max_cards: int = 30,
    include_suspended: bool = False,
) -> str:
    days = max(days, 1)
    with closing(store.open_readonly()) as db:
        meta = dict(db.execute("select key, value from meta"))
        rollover = int(meta["rollover"]) * 3600
        today = f"date('now', 'localtime', '-{rollover} seconds'"
        first, last = db.execute(f"select {today}, ?), {today})", (f"-{days - 1} days",)).fetchone()
        cards = _scope(db, decks, include_suspended, {"rollover": rollover, "first": first})

    age = round((time.time() - float(meta["synced_at"])) / 60)
    lines = [
        f"Window: {first} to {last} ({days} days)",
        f"Scope: {', '.join(decks) if decks else 'all decks'};"
        f" suspended cards {'included' if include_suspended else 'excluded'}",
        f"Last synced: {age} minutes ago",
    ]
    if not cards:
        return "\n".join([*lines, "", "No cards in this scope have a qualifying review."])
    n, again = _totals(cards)
    p = again / n
    young, mature = map(_rate, _by_maturity(cards))
    lines.insert(
        2,
        f"Cards: {len(cards)}; reviews: {n}; overall Again rate p = {p:.1%}"
        f" (young {_percent(young)}, mature {_percent(mature)})",
    )

    lines += [
        "",
        "## Decks",
        "deck | cards_young | cards_mature | reviews | again | score | score_young | score_mature",
    ]
    lines += _tree_lines(_tree(cards), (p, young, mature), min_cards)

    for card in cards:
        card["score"] = score(card["again"], card["n"], p, CARD_PRIOR)
    cards.sort(key=lambda c: (-c["score"], -(c["difficulty"] or 0), c["card_id"]))
    listed = cards[: max(max_cards, 0)]
    lines += ["", f"## Hardest cards ({len(listed)} of {len(cards)})"]
    for card in listed:
        lines += _card_lines(card)
    return "\n".join(lines)


def _scope(db, decks, include_suspended, args):
    """The cards that pass the filters and were reviewed in the window."""
    where, ids = [], []
    for deck in decks or []:
        clause, found = queries._deck_filter(db, deck)
        if not found:
            raise ValueError(f"No deck named {deck!r}")
        where.append(clause)
        ids += found
    reviewed = {row["card_id"]: row for row in db.execute(REVIEWS, args)}
    sql = (
        "select c.id as card_id, c.note_id, c.ord + 1 as card, d.name as deck, c.lapses,"
        " c.difficulty, c.stability, c.due_date, c.state, c.interval_days, n.front from cards c"
        " join notes n on n.id = c.note_id left join decks d on d.id = c.deck_id"
    )
    conditions = [f"({' or '.join(where)})"] if where else []
    if not include_suspended:
        conditions.append("not c.suspended")
    if conditions:
        sql += " where " + " and ".join(conditions)
    return [
        dict(row) | {"n": found["n"], "again": found["again"]}
        for row in db.execute(sql, ids)
        if (found := reviewed.get(row["card_id"]))
    ]


def _totals(cards):
    return sum(c["n"] for c in cards), sum(c["again"] for c in cards)


def _by_maturity(cards):
    """The young and the mature cards, as they are now rather than when reviewed."""
    young, mature = [], []
    for card in cards:
        is_mature = card["state"] == "review" and card["interval_days"] >= MATURE_DAYS
        (mature if is_mature else young).append(card)
    return young, mature


def _rate(cards):
    n, again = _totals(cards)
    return again / n if n else None


def _percent(value):
    return "-" if value is None else f"{value:.1%}"


def _tree(cards):
    """Nested decks, each holding the cards of its whole subtree."""
    root = {"children": {}}
    for card in cards:
        node = root
        for part in (card["deck"] or "(unknown)").split("::"):
            node = node["children"].setdefault(
                store.fold(part), {"name": part, "cards": [], "children": {}}
            )
            node["cards"].append(card)
    return root["children"].values()


def _tree_lines(nodes, rates, min_cards, depth=0):
    """Siblings by score, highest first. Small subdecks only count towards their parent."""
    rows = []
    for node in nodes:
        name = node["name"]
        # a deck whose cards are all in one subdeck says nothing more than the subdeck
        while len(node["children"]) == 1:
            [child] = node["children"].values()
            if len(child["cards"]) != len(node["cards"]):
                break
            node = child
            name += "::" + node["name"]
        cards = node["cards"]
        if depth and len(cards) < min_cards:
            continue
        n, again = _totals(cards)
        rows.append((score(again, n, rates[0], DECK_PRIOR), again / n, n, name, node))
    lines = []
    for value, rate, n, name, node in sorted(rows, key=lambda r: (-r[0], r[3])):
        groups = _by_maturity(node["cards"])
        # each group is pulled towards its own overall rate
        split = [
            score(*_totals(group)[::-1], p, DECK_PRIOR) if group else None
            for group, p in zip(groups, rates[1:])
        ]
        lines.append(
            f"{'  ' * depth}{name} | {len(groups[0])} | {len(groups[1])} | {n} | {rate:.1%}"
            f" | {value:.1%} | {_percent(split[0])} | {_percent(split[1])}"
        )
        lines += _tree_lines(node["children"].values(), rates, min_cards, depth + 1)
    return lines


def _card_lines(card):
    front = " ".join(card["front"].split()) or "(no text)"
    if len(front) > FRONT_LENGTH:
        front = front[:FRONT_LENGTH] + "…"
    words = [
        f"{card['note_id']} c{card['card']}",
        f'deck="{card["deck"]}"',
        f"again={card['again']}/{card['n']}",
        f"lapses={card['lapses']}",
    ]
    if card["difficulty"] is not None:
        words.append(f"diff={card['difficulty']:.1f}")
    if card["stability"] is not None:
        words.append(f"stab={card['stability']:.1f}")
    if card["due_date"]:
        words.append(f"due={card['due_date']}")
    return [" ".join(words), "  " + front]
