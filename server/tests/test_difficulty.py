"""find_difficult_cards, on a mirror filled directly with made-up reviews."""

from datetime import datetime, timedelta

import pytest

from rusuban import difficulty, store

DECKS = {1: "Med", 2: "Med::Renal", 3: "Med::Renal::Drugs", 4: "Med::Endo", 5: "Lang::Ja"}


@pytest.fixture(autouse=True)
def account(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path))
    with store.account_for("test-token"):
        yield


def at(days_ago, minute=0):
    """A review time in milliseconds, at midday."""
    noon = datetime.now().replace(hour=12, minute=minute, second=0, microsecond=0)
    return int((noon - timedelta(days=days_ago)).timestamp() * 1000)


def mirror(cards):
    """cards: (deck id, [(days ago, rating, kind, minute)], suspended) for card 1, 2, ..."""
    payload = {
        "full": True,
        "bookmark": {"usn": 1, "scm": 1},
        "rollover": 4,
        "deleted": {"cards": [], "notes": []},
        "notes": [],
        "cards": [],
        "revlog": [],
        "decks": [[i, name, None, None, None] for i, name in DECKS.items()],
        "notetypes": [],
    }
    for number, (deck, reviews, *suspended) in enumerate(cards, 1):
        payload["notes"].append([number, 1, f"<b>front {number}</b>", ""])
        payload["cards"].append(
            [number, number, deck, 0, "review", int(bool(suspended and suspended[0])), 0, 0,
             "2030-01-01", None, 10, 5, 2, 3.0, 5.0]
        )
        for days_ago, rating, *rest in reviews:
            kind = rest[0] if rest else "review"
            minute = rest[1] if len(rest) > 1 else 0
            # the card number keeps ids unique
            payload["revlog"].append([at(days_ago, minute) + number, number, rating, 1, kind])
    store.apply(payload)


def deck_rows(text):
    """The deck table's lines, as (indented name, cards, reviews)."""
    table = text.split("## Decks\n")[1].split("\n\n")[0].splitlines()[1:]
    rows = (r.split(" | ") for r in table)
    return [(row[0], int(row[1]) + int(row[2]), int(row[3])) for row in rows]


def test_only_the_first_review_of_a_day_in_review_counts():
    mirror([(2, [
        (5, 3),
        (5, 1, "review", 1),  # same day again
        (4, 1, "learn"),
        (4, 1, "review", 1),  # the day began with a learning step
        (3, 1, "relearn"),
        (2, 1, "filtered"),  # cramming
        (2, 3, "review", 1),  # still counts: the cram doesn't
        (1, 0, "manual"),
        (1, 0, "rescheduled", 1),
        (100, 1),  # before the window
    ])])
    text = difficulty.find_difficult_cards()
    assert "Cards: 1; reviews: 2; overall Again rate p = 0.0%" in text
    assert "again=0/2 lapses=2 diff=5.0 stab=3.0 due=2030-01-01\n  front 1" in text


def test_subdecks_count_once_and_small_ones_are_hidden():
    mirror(
        [(3, [(1, 1)])] * 3  # Med::Renal::Drugs
        + [(2, [(1, 3)])]  # Med::Renal
        + [(4, [(1, 3)])]  # Med::Endo, small
        + [(5, [(1, 3)])]  # Lang::Ja
    )
    assert deck_rows(difficulty.find_difficult_cards(min_cards=3)) == [
        ("Med", 5, 5),
        ("  Renal", 4, 4),
        ("    Drugs", 3, 3),
        ("Lang::Ja", 1, 1),  # merged with its only child, and listed although small
    ]


def test_young_and_mature_go_by_the_card_now():
    mirror([(2, [(1, 1), (2, 3)]), (2, [(1, 3)]), (2, [(1, 1)]), (4, [(1, 3)])])
    with store.writing() as db:
        db.execute("update cards set interval_days = 21 where id in (2, 3, 4)")
        # a lapse: young, along with the reviews from before it
        db.execute("update cards set state = 'relearning' where id = 3")
    text = difficulty.find_difficult_cards(min_cards=1)
    assert "p = 40.0% (young 66.7%, mature 0.0%)" in text
    rows = {r[0].strip(): r[1:] for r in (line.split(" | ") for line in text.splitlines())}
    young, mature = difficulty.score(2, 3, 2 / 3, 50), difficulty.score(0, 1, 0, 50)
    assert rows["Renal"][:4] == ["2", "1", "4", "50.0%"]
    assert rows["Renal"][5:] == [f"{young:.1%}", f"{mature:.1%}"]
    assert rows["Endo"][5:] == ["-", "0.0%"]


def test_few_reviews_are_pulled_towards_the_overall_rate():
    assert difficulty.score(3, 5, 0.1, 50) < difficulty.score(60, 300, 0.1, 50)


def test_cards_are_ranked_and_capped():
    mirror([(2, [(1, 3)]), (2, [(1, 1), (2, 1)]), (2, [(1, 1)])])
    text = difficulty.find_difficult_cards(max_cards=2)
    assert "## Hardest cards (2 of 3)\n2 c1 " in text
    assert "\n3 c1 " in text and "\n1 c1 " not in text


def test_filters():
    mirror([(3, [(1, 3)]), (4, [(1, 3)], True), (5, [(1, 3)])])
    assert deck_rows(difficulty.find_difficult_cards(["med"])) == [("Med::Renal::Drugs", 1, 1)]
    assert "Cards: 2;" in difficulty.find_difficult_cards(["med", "lang"])
    assert "Cards: 2;" in difficulty.find_difficult_cards(["med"], include_suspended=True)
    with pytest.raises(ValueError, match="No deck"):
        difficulty.find_difficult_cards(["nope"])


def test_empty_scope():
    mirror([(2, [(1, 1, "learn")])])
    assert "No cards in this scope" in difficulty.find_difficult_cards()
