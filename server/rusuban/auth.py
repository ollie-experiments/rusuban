"""Every HTTP request except /ping must carry the API token."""

import os
import secrets

from starlette.responses import JSONResponse

from . import store


def token_path():
    return store.data_dir() / "token"


def load_token():
    """RUSUBAN_TOKEN, else the token file, which is created on first launch."""
    if configured := os.environ.get("RUSUBAN_TOKEN", "").strip():
        return configured
    path = token_path()
    if path.exists() and (saved := path.read_text().strip()):
        return saved
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    # restrict the file before the token goes into it
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(token + "\n")
    print(f"Generated API token: {token}\nSaved to {path}", flush=True)
    return token


class RequireToken:
    def __init__(self, app, token):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope, receive, send):
        public = scope.get("path") == "/ping"
        if scope["type"] != "lifespan" and not public and not self._allowed(scope):
            response = JSONResponse(
                {"error": "missing or invalid token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return await response(scope, receive, send)
        await self.app(scope, receive, send)

    def _allowed(self, scope):
        header = dict(scope["headers"]).get(b"authorization", b"")
        scheme, _, token = header.partition(b" ")
        return scheme.lower() == b"bearer" and secrets.compare_digest(token, self.token)
