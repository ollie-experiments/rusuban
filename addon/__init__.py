"""Sends changes to the Rusuban server after each AnkiWeb sync."""

import functools
import gzip
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from aqt import gui_hooks, mw
from aqt.addons import AddonsDialog, ConfigEditor
from aqt.qt import QAction, QEventLoop, QMenu, qconnect
from aqt.utils import showInfo, showWarning, tooltip

from . import export

# ignore any system proxy: the server is on this machine
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_manual = False
# Anki keeps user_files when an add-on is updated
LAST_SYNCED = Path(__file__).parent / "user_files" / "last_synced.json"


def _server():
    """The sync URL for this profile, and the API token."""
    config = mw.addonManager.getConfig(__name__)
    base = config["server_url"].rstrip("/")
    url = f"{base}/sync/{urllib.parse.quote(mw.pm.name, safe='')}"
    return url, config.get("token", "").strip()


def _request(url, token, payload=None, timeout=10):
    request = urllib.request.Request(url)
    request.add_header("Authorization", f"Bearer {token}")
    # proxies such as Cloudflare may block urllib's default
    request.add_header("User-Agent", "Rusuban-addon")
    if payload is not None:
        request.data = gzip.compress(json.dumps(payload).encode(), compresslevel=1)
        request.add_header("Content-Type", "application/json")
        request.add_header("Content-Encoding", "gzip")
    with _opener.open(request, timeout=timeout) as response:
        return json.load(response)


def _report(message, manual):
    if manual:
        showInfo(message, parent=mw, title="Rusuban")
    else:
        tooltip(message.replace("\n", "<br>"), parent=mw)


def _fail(explanation):
    """A modal dialog, for syncs the user started and automatic ones alike."""
    showWarning(
        f"{explanation}\n\nAnki itself is unaffected. The next successful Rusuban sync"
        " will send anything that was missed.",
        # not the default, the active window: that can be Anki's sync progress
        # window, which would take this dialog with it when it closes
        parent=mw,
        title="Rusuban sync failed",
    )


def _describe(error):
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 401:
            return 'The server rejected the token. Set "token" in Tools > Rusuban > Configure.'
        if error.code == 409:
            return "The server's copy changed during this sync. Sync again."
        return f"The server returned error {error.code}. Its log has the details."
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, ConnectionRefusedError):
            return "The server isn't running. Start it with: uv run rusuban"
        return f"Couldn't reach the server: {error.reason}"
    return f"{type(error).__name__}: {error}"


def _summary(result):
    lines = [f"Rusuban: {'full' if result['full'] else 'delta'} sync complete."]
    for table, counts in result["counts"].items():
        lines.append(
            f"{table}: {counts['added']} added, {counts['updated']} updated,"
            f" {counts['deleted']} deleted"
        )
    return "\n".join(lines)


def _last_synced():
    """When each profile last reached the server, as timestamps."""
    try:
        return json.loads(LAST_SYNCED.read_text())
    except (OSError, ValueError):
        return {}


def _record_sync(profile):
    LAST_SYNCED.parent.mkdir(exist_ok=True)
    LAST_SYNCED.write_text(json.dumps(_last_synced() | {profile: datetime.now().timestamp()}))


def last_synced_label(profile):
    timestamp = _last_synced().get(profile)
    if not timestamp:
        return "Last synced: never"
    when = datetime.fromtimestamp(timestamp)
    time = f"{when.hour % 12 or 12}:{when:%M}{'am' if when.hour < 12 else 'pm'}"
    if when.date() != datetime.now().date():
        time = f"{when.day} {when:%b}, {time}"
    return f"Last synced {time}"


def _upload(url, token, payload, profile, manual):
    try:
        result = _request(url, token, payload, timeout=60)
        # recorded here, not on the main thread, so a sync on quit still counts
        _record_sync(profile)
        report = functools.partial(_report, _summary(result), manual)
    except Exception as error:
        report = functools.partial(_fail, _describe(error))
    try:
        mw.taskman.run_on_main(report)
    except RuntimeError:  # Anki is quitting
        pass


def _in_background(task):
    """Run task off the main thread, and wait for it without freezing the window.

    The hook mustn't return early: on quit, Anki closes the collection next.
    """
    loop = QEventLoop()
    done = []

    def on_done(future):
        done.append(future)
        loop.quit()

    # joins Anki's own sync progress window if that's still open
    mw.progress.start(label="Syncing Rusuban...", immediate=True)
    try:
        mw.taskman.run_in_background(task, on_done)
        if not done:
            loop.exec()
    finally:
        mw.progress.finish()
    return done[0].result()


def after_sync():
    global _manual
    manual, _manual = _manual, False
    if mw.col is None:
        return
    try:
        url, token = _server()
        col = mw.col

        def read():
            return export.read(col, _request(url, token)["bookmark"])

        payload = _in_background(read)
    except Exception as error:
        _fail(_describe(error))
        return
    if payload is None:
        _report("Rusuban skipped: the AnkiWeb sync didn't finish.", manual)
        return
    # non-daemon, so quitting Anki waits for the upload
    threading.Thread(target=_upload, args=(url, token, payload, mw.pm.name, manual), daemon=False).start()


def sync_both():
    global _manual
    if mw.media_syncer.is_syncing():
        tooltip("Anki is still syncing media. Try again when it finishes.")
        return
    _manual = True
    mw.on_sync_button_clicked()


def configure():
    """The same editor as Tools > Add-ons > Config."""
    module = mw.addonManager.addonFromModule(__name__)
    dialog = AddonsDialog(mw.addonManager)
    ConfigEditor(dialog, module, mw.addonManager.getConfig(module))


def _setup_menu():
    menu = QMenu("Rusuban", mw)
    mw.form.menuTools.addMenu(menu)

    sync = QAction("Sync AnkiWeb and Rusuban", mw)
    qconnect(sync.triggered, sync_both)
    last = QAction("Last synced: never", mw)
    last.setEnabled(False)
    config = QAction("Configure", mw)
    # stop macOS moving an item with this name into the application menu
    config.setMenuRole(QAction.MenuRole.NoRole)
    qconnect(config.triggered, configure)
    for action in (last, sync, config):
        menu.addAction(action)

    qconnect(menu.aboutToShow, lambda: last.setText(last_synced_label(mw.pm.name)))


gui_hooks.sync_did_finish.append(after_sync)
_setup_menu()
