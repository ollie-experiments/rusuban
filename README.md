# Rusuban

A local copy of your Anki collection that agents can query over MCP, and propose changes to.

After each AnkiWeb sync, the add-on in `addon/` sends what changed to a server on
`127.0.0.1`. If the server isn't running, the next sync catches up.

## Setup

Start the server (its Python needs SQLite 3.43 or later):

```bash
make run            # or: make run PORT=9000
```

Or run the Docker image instead. Publish the port on localhost only, as traffic is
not encrypted:

```bash
docker run -d -p 127.0.0.1:8787:8787 -v rusuban:/data ghcr.io/ollie-experiments/rusuban
```

To reach the server through a tunnel or reverse proxy, name its hostname in
`RUSUBAN_ALLOWED_HOSTS` (comma-separated), for example with
`-e RUSUBAN_ALLOWED_HOSTS=rusuban.example.com`. Other hostnames get
`Invalid host header`. Use `https://` only, or the token travels unencrypted.

`make dev` starts the server with a temporary
[Cloudflare tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/),
which needs `cloudflared` and no allowed hostname. It prints a new `trycloudflare.com` URL
each time; add `/mcp` for the MCP endpoint. Anyone with the URL can reach the server, so
only your token protects your data.

For a fixed URL, you need a domain on your Cloudflare account. Create a tunnel once,
replacing the example hostname:

```bash
cloudflared tunnel login
cloudflared tunnel create rusuban
cloudflared tunnel route dns rusuban rusuban.example.com
```

Then `make dev TUNNEL=rusuban` serves `https://rusuban.example.com/mcp`, or set `TUNNEL`
in the `Makefile` to make it the default.

Every request except `/ping` must send an API key as `Authorization: Bearer <key>`. Each
key has its own data, so give every Anki profile its own key. On first launch the server
generates one, prints it and saves it to `~/Library/Application Support/Rusuban/token`. To
read it again:

```bash
cat "$HOME/Library/Application Support/Rusuban/token"
```

With Docker:

```bash
docker exec <container> cat /data/token
```

To add a key for another profile, print a new one and restart the server:

```bash
make new_token
```

With Docker, use `docker exec <container> rusuban new-token`.

To choose the keys yourself, set `RUSUBAN_TOKEN` (comma-separated), which replaces the
file. Replacing a key starts a new, empty mirror, filled by the next sync.

`GET /ping` returns the commit the server is running:

```bash
curl http://127.0.0.1:8787/ping
```

Install the add-on, then restart Anki:

```bash
make install_addon
```

In each Anki profile, open **Tools → Rusuban → Configure** and paste that profile's key.

Connect an agent, for example Claude Code:

```bash
claude mcp add --transport http rusuban http://127.0.0.1:8787/mcp \
  --header "Authorization: Bearer <key>"
```

Sync from **Tools → Rusuban → Sync AnkiWeb and Rusuban**, or just sync Anki as usual.

**Tools → Rusuban → Configure** also chooses the decks each profile syncs. New decks, including
subdecks of unselected ones, are selected by default. The next sync after a change sends
everything again, which removes unselected decks from the server.

## Searching

`search_notes` returns one entry per note, with its cards. Its `text` matches the front and back, or only the cloze text on cloze notes. It takes whole words, `and`, `or`, `not`, brackets, `"phrases"`
and `furo*`, `*mide` or `*osem*` (3 characters or more). Operators work in any case;
quote them to search for the word. All matching ignores case.

Results are compact text grouped by deck, giving each reviewed card's Again count and stability, leaving out scheduling and, on cloze notes,
`extra`; `include_details` adds those, and is meant for questions about scheduling. A note counts as suspended only if all its
cards are, in searches, in suspended counts and when unsuspending, which unsuspends every card.

Searches with more than 100 results fail, asking the agent
to narrow them.

## Proposing changes

Agents can edit a note's text, suspend or unsuspend it, or create one (`edit_note`,
`suspend_note`, `unsuspend_note`, `create_note`, or several at once with `batch_note`). These are only
queued: your AnkiWeb collection stays the source of truth, and the server's copy changes
only by syncing. `get_notes` and `search_notes` show what is queued alongside the current
note, and agents can revise it (`update_pending_change`) or withdraw it
(`discard_pending_change`). Repeated edits of a note merge into one.

`batch_note` and `suggest_changes` take an optional `title` of 1 to 3 words for the set,
which agents are asked to give for more than 3 changes. Queued changes keep the title of the last titled batch that
touched them.

The add-on can't apply the queue yet. It is served at:

- `GET /changes`: each change's `id`, `revision`, `kind`, `note_id`, `data` (proposed
  values), `base` (values when first proposed), `title` (or null) and `stale` (the note has changed since).
- `POST /changes/resolve` with `{"applied": [...], "rejected": [...]}`. Each entry is
  `{"id", "revision"}`; applied ones also echo `data`, and applied new notes give their
  `note_id`. If an agent revised a change after it was fetched, a rejection is ignored and
  an application keeps the revision as a further edit.

### Suggestions (UI demo)

`suggest_changes` shows edits, suspensions, unsuspensions and new notes in an
[MCP App](https://github.com/modelcontextprotocol/ext-apps), for hosts that support them
(others get a text summary). A note's edit and
suspension or unsuspension show as one card, ticked together. It takes the same items as `batch_note`, each with an optional
`reason` (shown on hover; touch screens have a **Reasons** toggle), plus a required
`session_id`: `new_session` on the first call in a chat, then the ID that call returns. A new set marks the session's
earlier unsent sets as out of date. Tick the changes you want
and press **Send to desktop Anki**, or
**Reject** with nothing ticked to dismiss the set.

This is only a demo of the interface: **sending queues nothing**. The view calls two tools
hidden from the agent, `send_suggestions`, `reject_suggestions` and `get_suggestion_status`,
which save what was sent, rejected or outdated with the synced data, for the last 100 sets.

## What is stored

- Notes: two text fields, as HTML and as plain text for searching. `Text` + `Extra`/`Back Extra`, `Front` + `Back`,
  `FrontText` + `BackText` or `Simplified` + `Meaning`. Other note types (such as
  image occlusion) are stored without text.
- Cards: deck, state, suspended, buried, flag, due date or new position, interval,
  reps, lapses, FSRS stability and difficulty.
- Review log: time, rating, interval and type.
- Deck names, daily limits and desired retention; note type names.
- Queued changes.

No media. One database per API key, named from a hash of the key, in
`~/Library/Application Support/Rusuban` (`RUSUBAN_DATA_DIR` to change). `--port` (or `-p`, or `RUSUBAN_PORT`) changes the port; also set
the server URL in **Tools → Rusuban → Configure**.

## How syncing works

The server saves a bookmark (`usn`, `scm`) with the data. The add-on reads it and
sends rows with a newer `usn` plus deletions. It sends everything if there is no
bookmark or the collection's schema time changed. It sends nothing while any local
change hasn't reached AnkiWeb.

Data synced by a version that didn't keep HTML is sent again in full on the next sync.

## Tests

```bash
make test
```

They use Anki's own sync server on localhost, never AnkiWeb.
