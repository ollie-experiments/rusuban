"""MCP server for agents, plus the sync endpoint the Anki add-on uses."""

import functools
import gzip
import json
import os
import sqlite3
import subprocess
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

from . import auth, queries, store

# the Docker image binds 0.0.0.0; see allowed_hosts() for which requests it answers
HOST = os.environ.get("RUSUBAN_HOST", "127.0.0.1")
PORT = int(os.environ.get("RUSUBAN_PORT", 8787))

INSTRUCTIONS = """A read-only mirror of the user's Anki collection, as of their last sync.
Cloze notes keep {{c1::...}} markup in `front`. Notes such as image occlusion have no text.
Card state is new, learning, review or relearning; `suspended` is separate from state.
Review ratings: 1 again, 2 hard, 3 good, 4 easy."""

SEARCH_HELP = """Find cards by text, deck (with subdecks), tag (with subtags), state or
suspension. All matching ignores case. order: new_position, lapses, difficulty, due or newest.
Fails if more than 100 cards match, so search narrowly.

text searches whole words in a note's fields and tags:
  heart failure       both words (same as: heart and failure)
  heart or renal      either
  renal not adrenal   exclude
  (heart or renal) failure
  "heart failure"     exact phrase
  furo*  *mide  *osem*   starts with, ends with, contains (3 characters or more)
  "heart fail"*       phrase whose last word is partial
and, or, not are always operators: to search for the word itself, quote it, e.g.
"does not cross". There are no synonyms or stemming: use or, e.g. kidney or kidneys."""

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


def tool(function, description):
    @functools.wraps(function)
    def explained(*args, **kwargs):
        # other exceptions reach the agent without their message
        try:
            return function(*args, **kwargs)
        except (ValueError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    # lets clients group these as read-only, so they can all be allowed at once
    annotations = ToolAnnotations(read_only_hint=True)
    mcp.tool(description=description, annotations=annotations)(explained)


tool(queries.overview, "Totals and how old the data is.")
tool(queries.list_decks, "Every deck with its daily limits and card counts (excluding subdecks).")
tool(
    queries.list_tags,
    "Tags with card and suspended counts, optionally filtered by prefix (any case)."
    " Fails if more than 100 tags match.",
)
tool(
    queries.search_cards,
    SEARCH_HELP,
)
tool(queries.get_note, "One note with its cards and their review history.")
tool(queries.review_summary, "Daily reviews, new cards, lapses and retention for recent days.")


@mcp.custom_route("/ping", methods=["GET"])
async def ping(request: Request):
    return JSONResponse({"commit": COMMIT})


@mcp.custom_route("/sync", methods=["GET"])
async def get_bookmark(request: Request):
    found = await run_in_threadpool(store.bookmark)
    return JSONResponse({"bookmark": found})


@mcp.custom_route("/sync", methods=["POST"])
async def post_changes(request: Request):
    # requiring JSON means web pages can't post here without a CORS preflight
    if request.headers.get("content-type") != "application/json":
        return JSONResponse({"error": "expected JSON"}, status_code=415)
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


def main():
    app = create_app()
    source = "RUSUBAN_TOKEN" if os.environ.get("RUSUBAN_TOKEN", "").strip() else auth.token_path()
    print(f"Rusuban MCP server: http://{HOST}:{PORT}/mcp\nAPI keys from {source}", flush=True)
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
