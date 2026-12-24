# Rusuban

A local, read-only copy of your Anki collection that agents can query over MCP.

After each AnkiWeb sync, the add-on in `addon/` sends what changed to a server on
`127.0.0.1`. If the server isn't running, the next sync catches up.

## Setup

Start the server:

```bash
uv run --project server rusuban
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

On first launch the server generates an API token, prints it and saves it to
`~/Library/Application Support/Rusuban/token`. Every request except `/ping` must send it as
`Authorization: Bearer <token>`. To read it again:

```bash
cat "$HOME/Library/Application Support/Rusuban/token"
```

With Docker:

```bash
docker exec <container> cat /data/token
```

To choose the token yourself, set `RUSUBAN_TOKEN`. To replace a generated one,
delete the file and restart the server.

`GET /ping` returns the commit the server is running:

```bash
curl http://127.0.0.1:8787/ping
```

Install the add-on, then restart Anki:

```bash
ln -s "$PWD/addon" "$HOME/Library/Application Support/Anki2/addons21/rusuban"
```

In Anki, open **Tools → Add-ons → Rusuban → Config** and paste the token into
`token`.

Connect an agent, for example Claude Code:

```bash
claude mcp add --transport http rusuban http://127.0.0.1:8787/mcp \
  --header "Authorization: Bearer <token>"
```

Sync from **Tools → Rusuban → Sync AnkiWeb and Rusuban**, or just sync Anki as usual.

## What is stored

- Notes: tags and two text fields. `Text` + `Extra`/`Back Extra`, `Front` + `Back`,
  `FrontText` + `BackText` or `Simplified` + `Meaning`. Other note types (such as
  image occlusion) are stored without text.
- Cards: deck, state, suspended, buried, flag, due date or new position, interval,
  reps, lapses, FSRS stability and difficulty.
- Review log: time, rating, interval and type.
- Deck names, daily limits and desired retention; note type names.

No media. One database per Anki profile, in `~/Library/Application Support/Rusuban`
(`RUSUBAN_DATA_DIR` to change). `RUSUBAN_PORT` changes the port; also set
`server_url` in the add-on config.

## How syncing works

The server saves a bookmark (`usn`, `scm`) with the data. The add-on reads it and
sends rows with a newer `usn` plus deletions. It sends everything if there is no
bookmark or the collection's schema time changed. It sends nothing while any local
change hasn't reached AnkiWeb.

## Tests

```bash
cd server && uv run pytest
```

They use Anki's own sync server on localhost, never AnkiWeb.
