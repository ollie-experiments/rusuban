"""Sends changes to the Rusuban server after each AnkiWeb sync."""

import gzip
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

from aqt import gui_hooks, mw
from aqt.qt import QAction, QMenu, qconnect
from aqt.utils import showInfo, tooltip

from . import export

# ignore any system proxy: the server is on this machine
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_manual = False


def _server():
    """The sync URL for this profile, and the API token."""
    config = mw.addonManager.getConfig(__name__)
    base = config["server_url"].rstrip("/")
    url = f"{base}/sync/{urllib.parse.quote(mw.pm.name, safe='')}"
    return url, config.get("token", "").strip()


def _request(url, token, payload=None, timeout=2):
    request = urllib.request.Request(url)
    request.add_header("Authorization", f"Bearer {token}")
    if payload is not None:
        request.data = gzip.compress(json.dumps(payload).encode(), compresslevel=1)
        request.add_header("Content-Type", "application/json")
        request.add_header("Content-Encoding", "gzip")
    with _opener.open(request, timeout=timeout) as response:
        return json.load(response)


def _report(message, manual):
    if manual:
        showInfo(message, title="Rusuban")
    else:
        tooltip(message.replace("\n", "<br>"))


def _describe(error):
    if isinstance(error, urllib.error.HTTPError) and error.code == 401:
        return 'Rusuban rejected the token. Set "token" in the Rusuban add-on config.'
    if isinstance(error, urllib.error.HTTPError):
        return f"Rusuban sync failed: server returned {error.code}."
    if isinstance(error, urllib.error.URLError):
        return "Rusuban server isn't running. Start it with: uv run rusuban"
    return f"Rusuban sync failed: {error}"


def _summary(result):
    lines = [f"Rusuban: {'full' if result['full'] else 'delta'} sync complete."]
    for table, counts in result["counts"].items():
        lines.append(
            f"{table}: {counts['added']} added, {counts['updated']} updated,"
            f" {counts['deleted']} deleted"
        )
    return "\n".join(lines)


def _upload(url, token, payload, manual):
    try:
        message = _summary(_request(url, token, payload, timeout=60))
    except Exception as error:
        message = _describe(error)
    try:
        mw.taskman.run_on_main(lambda: _report(message, manual))
    except RuntimeError:  # Anki is quitting
        pass


def after_sync():
    global _manual
    manual, _manual = _manual, False
    if mw.col is None:
        return
    try:
        url, token = _server()
        bookmark = _request(url, token)["bookmark"]
        # read on the main thread: Anki may close the collection right after this
        payload = export.read(mw.col, bookmark)
    except Exception as error:
        _report(_describe(error), manual)
        return
    if payload is None:
        _report("Rusuban skipped: the AnkiWeb sync didn't finish.", manual)
        return
    # non-daemon, so quitting Anki waits for the upload
    threading.Thread(target=_upload, args=(url, token, payload, manual), daemon=False).start()


def sync_both():
    global _manual
    if mw.media_syncer.is_syncing():
        tooltip("Anki is still syncing media. Try again when it finishes.")
        return
    _manual = True
    mw.on_sync_button_clicked()


def _setup_menu():
    # macOS only shows top-level menu bar entries that are menus
    menu = QMenu("Rusuban", mw)
    action = QAction("Sync AnkiWeb and Rusuban", mw)
    qconnect(action.triggered, sync_both)
    menu.addAction(action)
    mw.form.menubar.addMenu(menu)


gui_hooks.sync_did_finish.append(after_sync)
_setup_menu()
