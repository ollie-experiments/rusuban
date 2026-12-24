"""Every HTTP request except /ping must carry an API key, which selects the data."""

import os
import secrets

from starlette.responses import JSONResponse

from . import store


def token_path():
    return store.data_dir() / "token"


def load_tokens():
    """RUSUBAN_TOKEN (comma-separated), else the token file (one per line).

    The file is created with one key on first launch.
    """
    if configured := _split(os.environ.get("RUSUBAN_TOKEN", "").split(",")):
        return configured
    path = token_path()
    if path.exists() and (saved := _split(path.read_text().splitlines())):
        return saved
    token = add_token()
    print(f"Generated API token: {token}\nSaved to {path}", flush=True)
    return [token]


def add_token():
    """Append a new key to the token file and return it."""
    path = token_path()
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    # restrict the file before the token goes into it
    path.touch(mode=0o600)
    path.chmod(0o600)
    saved = path.read_text()
    if saved and not saved.endswith("\n"):
        saved += "\n"
    path.write_text(saved + token + "\n")
    return token


def _split(values):
    return [value.strip() for value in values if value.strip()]


class RequireToken:
    def __init__(self, app, tokens):
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" or scope.get("path") == "/ping":
            return await self.app(scope, receive, send)
        token = self._match(scope)
        if token is None:
            response = JSONResponse(
                {"error": "missing or invalid token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return await response(scope, receive, send)
        with store.account_for(token):
            await self.app(scope, receive, send)

    def _match(self, scope):
        header = dict(scope["headers"]).get(b"authorization", b"")
        scheme, _, sent = header.partition(b" ")
        if scheme.lower() != b"bearer":
            return None
        matches = [t for t in self.tokens if secrets.compare_digest(sent, t.encode())]
        return matches[0] if matches else None
