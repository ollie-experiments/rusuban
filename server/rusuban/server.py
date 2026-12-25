"""MCP server for agents, plus the sync endpoint the Anki add-on uses."""

import argparse
import asyncio
import functools
import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import auth, changes, difficulty, queries, store, suggest

# the Docker image binds 0.0.0.0; see allowed_hosts() for which requests it answers
HOST = os.environ.get("RUSUBAN_HOST", "127.0.0.1")
PORT = int(os.environ.get("RUSUBAN_PORT", 8787))
# how long /changes/wait holds a request (under proxies' timeouts), and how often it looks
WAIT_SECONDS, WAIT_INTERVAL = 25, 1
# set on Ctrl+C or SIGTERM, so held requests are answered rather than cancelled
STOPPING = threading.Event()

INSTRUCTIONS = """A mirror of the user's Anki collection, as of their last sync.
Writes are only proposals: they are queued for the user to apply, and notes don't change until
then. Reads list queued changes under `pending`; check them before proposing more, and revise or
discard one rather than proposing it again.
Cloze notes keep {{c1::...}} markup in `front`. Notes such as image occlusion have no text.
Card state is new, learning, review or relearning; suspension is separate from state.
A note is suspended only if all of its cards are; suspending or unsuspending it applies to them all.
Review ratings: 1 again, 2 hard, 3 good, 4 easy."""

SEARCH_HELP = """Find notes by text, deck (with subdecks), state or
suspension. All matching ignores case. order: new_position, lapses, difficulty, due or newest.
Returns text: notes under a heading per deck, each with its id, front, a non-cloze note's extra,
and a line per card: cN (N of a {{cN:: cloze), state, again=Again presses/reviews and stab
(FSRS stability in days), the last two only once reviewed. Suspended notes have no card lines.
A note matches if one of its cards passes deck, state; suspended is about the whole note. Fails
if more than 100 notes match, so search narrowly. Queued new notes that would match are listed
last; text is matched against existing notes as they are now, not queued edits.

Leave include_details off for most searches, including when looking for notes to change or
improve: search plainly, then pass the relevant ones to get_notes, which also gives extra.
include_details is for narrow searches about scheduling, e.g. finding cards the user often gets
wrong. It adds cloze extra, card lines for suspended notes, and each card's id, flag, due date,
new position, interval, reps, lapses and difficulty.

Avoid filtering by subdeck: relevant cards filed elsewhere won't be surfaced. A text search
is more comprehensive.

text searches whole words in what reviewing shows: the front and back, or on cloze notes only
the cloze text. It doesn't search a cloze note's extra.
  heart failure       both words (same as: heart and failure)
  heart or renal      either
  renal not adrenal   exclude
  (heart or renal) failure
  "heart failure"     exact phrase
  furo*  *mide  *osem*   starts with, ends with, contains (3 characters or more)
  "heart fail"*       phrase whose last word is partial
and, or, not are always operators: to search for the word itself, quote it, e.g.
"does not cross". There are no synonyms or stemming: use or, e.g. kidney or kidneys."""

DIFFICULTY_HELP = """Show which decks and cards the user struggles with: a deck tree and the
hardest cards. Use this, not search_notes, for questions about weak areas.
Only the first answer of a card on each day counts, and only if the card was in review (not
learning or relearning); filtered deck reviews are left out. again is the share of those reviews
answered Again. score is that rate pulled towards the overall rate p, as if each deck had 50 more
reviews (each card 5) at p, so that a few reviews don't dominate; rank by it. Cards are sorted by
score, then FSRS difficulty. In the deck tree, cards_mature are review cards now at an interval of
21 days or more and cards_young all others, including learning and relearning; score_young and
score_mature are over all reviews of those cards, pulled towards that group's overall rate. A
failed mature card usually becomes young, so these don't measure young or mature retention, and
make mature cards look better. - means no cards. Cards not reviewed in the window aren't represented, and overdue
cards are failed more often, so backlogged decks look harder.
decks: names to include, with their subdecks (default all). days: review window. min_cards:
subdecks with fewer reviewed cards aren't listed, though their parent counts them. max_cards:
how many cards to list. A card's line has its note id and cN (N of a {{cN:: cloze), again=Again
presses/reviews in the window, lifetime lapses, diff, stab (days) and due date, then its front.
Use get_notes for extra or HTML."""

CLOZE_HELP = (
    " Keep each cloze deletion short, ideally under 5 words. For a longer one, consider whether"
    " it is easy to memorise, or would be better split into several deletions or a new card."
)

TITLE_HELP = (
    " title: 1 to 3 words saying what the changes have in common, e.g. \"Split renal clozes\";"
    " 4 or more words are rejected. Strongly encouraged: always give one for more than 3 changes."
)

SUGGEST_HELP = (
    "Show the user suggested edits, suspensions, unsuspensions and new notes, to tick the ones"
    " they want. To edit a note and also suspend or unsuspend it, send both items with its"
    " note_id: they show as one card, ticked together."
    " IMPORTANT: session_id is required. On your first call in a chat, set session_id to exactly"
    " \"new_session\". The result returns a real session_id: pass that on every later call in"
    " the same chat, never \"new_session\" again, so that each new set marks the earlier unsent"
    " ones as out of date (include anything from them that you still want the user to see)."
    " Never make one up or reuse one from another chat."
    " Ideal in an interactive chat, and preferred over the direct write tools, which often need"
    " the user's approval anyway."
    " Aim for 1 to 5 suggestions. Go beyond that only with good reason, as reviewing many is"
    " tiring: consider asking the user whether to start with one area of understanding."
    " Afterwards, don't justify each card: say in a sentence or two what you've done and let the"
    " user decide."
    " Takes the same items as batch_note, each with an optional reason: one short sentence,"
    " shown only when the user hovers over the card. Nothing is queued until the user sends"
    " the ones they ticked."
)


def current_commit():
    """Set by the Docker build; a source checkout asks git."""
    if built := os.environ.get("RUSUBAN_COMMIT", "").strip():
        return built
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


# read at startup, so a later checkout doesn't misreport the running code
COMMIT = current_commit()

mcp = MCPServer("rusuban", instructions=INSTRUCTIONS)


# the view that suggest_changes is shown in
VIEW_URI = "ui://rusuban/suggest.html"
VIEW_MIME = "text/html;profile=mcp-app"


@mcp.resource(VIEW_URI, mime_type=VIEW_MIME, meta={"ui": {"prefersBorder": False}})
def suggestions_view() -> str:
    return Path(__file__).with_name("view.html").read_text(encoding="utf-8")


def tool(function, description, read_only=True, destructive=False, ui=None, structured=None):
    @functools.wraps(function)
    def explained(*args, **kwargs):
        # other exceptions reach the agent without their message
        try:
            return function(*args, **kwargs)
        except (ValueError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    if read_only:
        # lets clients group these as read-only, so they can all be allowed at once
        annotations = ToolAnnotations(read_only_hint=True)
    else:
        annotations = ToolAnnotations(
            read_only_hint=False, destructive_hint=destructive, open_world_hint=False
        )
    meta = {"ui": ui} if ui else None
    mcp.tool(
        description=description, annotations=annotations, meta=meta, structured_output=structured
    )(explained)


tool(queries.overview, "Totals and how old the data is.")
tool(queries.list_decks, "Every deck with its daily limits, and note and card counts (excluding subdecks).")
tool(
    queries.search_notes,
    SEARCH_HELP,
    # plain text, without a second copy wrapped in JSON
    structured=False,
)
tool(
    queries.get_notes,
    "Up to 20 notes by id, with front and extra as HTML, any queued changes, and a line per card:"
    " state, again=Again presses/reviews, stab (FSRS stability in days), diff (FSRS difficulty),"
    " due date and recent (the last 5 ratings, oldest first; 1 = Again to 4 = Easy)."
    " Set include_review_log only when the exact time, rating, interval and kind of every review"
    " is needed, as it is long.",
    structured=False,
)
tool(queries.review_summary, "Daily reviews, new cards, lapses and retention for recent days.")
tool(difficulty.find_difficult_cards, DIFFICULTY_HELP, structured=False)
tool(changes.list_pending_changes, "Changes waiting for the user to apply, 100 at a time.")
tool(
    suggest.suggest_changes,
    SUGGEST_HELP + TITLE_HELP + CLOZE_HELP,
    ui={"resourceUri": VIEW_URI},
)
# called by the view only, never by the agent
tool(
    suggest.send_suggestions,
    "Queue the ticked suggestions.",
    read_only=False,
    ui={"visibility": ["app"]},
)
tool(
    suggest.reject_suggestions,
    "Dismiss a batch of suggestions.",
    read_only=False,
    ui={"visibility": ["app"]},
)
tool(
    suggest.get_suggestion_status,
    "Whether a batch of suggestions is open, sent, rejected or replaced.",
    ui={"visibility": ["app"]},
)
tool(
    changes.edit_note,
    "Propose an edit. Each field given replaces the whole field, so start from get_notes' HTML"
    " (or the pending value) and keep its markup, images and cloze deletions."
    " Editing a note again merges into its pending edit." + CLOZE_HELP,
    read_only=False,
)
tool(changes.unsuspend_note, "Propose unsuspending a suspended note, which unsuspends all of its cards.", read_only=False)
tool(changes.suspend_note, "Propose suspending a note, which suspends all of its cards.", read_only=False)
tool(
    changes.create_note,
    "Propose a new note in an existing deck, using an existing note type. front and extra are"
    " HTML (use <br> for line breaks); for cloze types, front holds the {{c1::...}} text."
    " Search first to avoid duplicates." + CLOZE_HELP,
    read_only=False,
)
tool(
    changes.batch_note,
    "Propose up to 100 edits, suspensions, unsuspensions and new notes at once, each with an"
    " action of edit, suspend, unsuspend or create and the same arguments as that tool. All or nothing."
    " Use this rather than separate calls for related changes."
    + TITLE_HELP
    + CLOZE_HELP,
    read_only=False,
)
tool(
    changes.update_pending_change,
    "Revise a queued edit or new note by its id. Fields given replace the queued values."
    + CLOZE_HELP,
    read_only=False,
    destructive=True,
)
tool(
    changes.discard_pending_change,
    "Withdraw a queued change by its id.",
    read_only=False,
    destructive=True,
)


@mcp.custom_route("/ping", methods=["GET"])
async def ping(request: Request):
    return JSONResponse({"commit": COMMIT})


@mcp.custom_route("/sync", methods=["GET"])
async def get_bookmark(request: Request):
    found = await run_in_threadpool(store.bookmark)
    return JSONResponse({"bookmark": found})


def not_json(request):
    """Requiring JSON means web pages can't post here without a CORS preflight."""
    if request.headers.get("content-type") != "application/json":
        return JSONResponse({"error": "expected JSON"}, status_code=415)
    return None


@mcp.custom_route("/changes", methods=["GET"])
async def get_changes(request: Request):
    def work():
        if not store.path().exists():
            return []
        with closing(store.open_readonly()) as db:
            return changes.pending(db)

    return JSONResponse({"changes": await run_in_threadpool(work)})


def queue_state():
    """A version of the queue that changes whenever it does, and the queued ids."""
    rows = []
    if store.path().exists():
        with closing(store.open_readonly()) as db:
            rows = db.execute("select id, revision from changes order by id").fetchall()
    version = hashlib.sha256(repr([tuple(row) for row in rows]).encode()).hexdigest()[:16]
    return {"version": version, "ids": [row["id"] for row in rows]}


@mcp.custom_route("/changes/wait", methods=["GET"])
async def wait_for_changes(request: Request):
    """Long poll: answer once the queue differs from version `since`, or after WAIT_SECONDS."""
    since = request.query_params.get("since")
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        found = await run_in_threadpool(queue_state)
        if found["version"] != since or time.monotonic() >= deadline or STOPPING.is_set():
            break
        if await request.is_disconnected():
            break
        await asyncio.sleep(WAIT_INTERVAL)
    return JSONResponse(found)


@mcp.custom_route("/changes/resolve", methods=["POST"])
async def resolve_changes(request: Request):
    if refused := not_json(request):
        return refused
    body = await request.body()

    def work():
        sent = json.loads(body)
        return changes.resolve(sent.get("applied", []), sent.get("rejected", []))

    try:
        return JSONResponse(await run_in_threadpool(work))
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    except KeyError as error:
        return JSONResponse({"error": f"missing {error}"}, status_code=400)


@mcp.custom_route("/sync", methods=["POST"])
async def post_changes(request: Request):
    if refused := not_json(request):
        return refused
    body = await request.body()

    def work():
        data = gzip.decompress(body) if request.headers.get("content-encoding") == "gzip" else body
        return store.apply(json.loads(data))

    try:
        return JSONResponse(await run_in_threadpool(work))
    except store.Conflict:
        return JSONResponse({"error": "bookmark changed"}, status_code=409)


def allowed_hosts():
    """localhost, plus names from RUSUBAN_ALLOWED_HOSTS such as a tunnel's."""
    extra = os.environ.get("RUSUBAN_ALLOWED_HOSTS", "").split(",")
    return ["127.0.0.1", "localhost", *(host.strip() for host in extra if host.strip())]


def create_app():
    tokens = auth.load_tokens()
    for token in tokens:
        with store.account_for(token):
            store.upgrade()
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # the SDK's own check only knows localhost; TrustedHostMiddleware covers it
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(auth.RequireToken, tokens=tokens)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts())
    return app


class Server(uvicorn.Server):
    def handle_exit(self, sig, frame):
        STOPPING.set()
        super().handle_exit(sig, frame)


def new_token():
    if os.environ.get("RUSUBAN_TOKEN", "").strip():
        sys.exit("RUSUBAN_TOKEN is set, which replaces the token file: add the key to it instead")
    # only the key goes to stdout, so it can be piped
    print(auth.add_token())
    print(f"Saved to {auth.token_path()}. Restart the server to use it.", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="rusuban", description="Run the Rusuban MCP server.")
    parser.add_argument(
        "-p", "--port", type=int, default=PORT,
        help="port to listen on (default: RUSUBAN_PORT, or 8787)",
    )
    parser.add_argument(
        "command", nargs="?", choices=["new-token"],
        help="new-token: add an API key, print it and exit",
    )
    args = parser.parse_args(argv)
    if args.command == "new-token":
        return new_token()
    port = args.port
    app = create_app()
    source = "RUSUBAN_TOKEN" if os.environ.get("RUSUBAN_TOKEN", "").strip() else auth.token_path()
    print(f"Rusuban MCP server: http://{HOST}:{port}/mcp\nAPI keys from {source}", flush=True)
    try:
        Server(uvicorn.Config(app, host=HOST, port=port)).run()
    except KeyboardInterrupt:  # raised again once the server has shut down
        pass


if __name__ == "__main__":
    main()
