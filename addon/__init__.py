"""Sends changes to the Rusuban server after each AnkiWeb sync, and shows how many are queued."""

import gzip
import io
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime

from aqt import gui_hooks, mw
from aqt.qt import QAction, QEventLoop, QMenu, qconnect
from aqt.utils import showInfo, showWarning, tooltip

from . import export, settings_dialog

# ignore any system proxy: the server is on this machine
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_manual = False
_pending = 0  # changes queued on the server, as last heard
_stop = threading.Event()  # set to retire the current listener
# the server answers within 25 s; after a failure, wait before asking again
WAIT_TIMEOUT, RETRY_SECONDS = 35, 10
# keys in mw.pm.profile, which Anki saves separately for each profile
TOKEN = "rusubanToken"
LAST_SYNCED = "rusubanLastSynced"
EXCLUDED = "rusubanExcludedDecks"
CONFIGURE_HINT = "Tools > Rusuban > Configure"


def _server():
    """The sync URL, and this profile's API key."""
    base = mw.addonManager.getConfig(__name__)["server_url"].rstrip("/")
    return f"{base}/sync", mw.pm.profile.get(TOKEN, "")


def _request(url, token, payload=None, timeout=10):
    request = urllib.request.Request(url)
    request.add_header("Authorization", f"Bearer {token}")
    # proxies such as Cloudflare may block urllib's default
    request.add_header("User-Agent", "Rusuban-addon")
    if payload is not None:
        body = io.BytesIO()
        # json.dump encodes in pieces, so the progress bar keeps moving
        with gzip.open(body, "wt", compresslevel=1) as out:
            json.dump(payload, out)
        request.data = body.getvalue()
        request.add_header("Content-Type", "application/json")
        request.add_header("Content-Encoding", "gzip")
    try:
        with _opener.open(request, timeout=timeout) as response:
            return json.load(response)
    except Exception as error:
        error.endpoint = f"{request.get_method()} {url}"  # for _describe
        raise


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
        # a server's error page is often HTML, which Qt would otherwise render
        textFormat="plain",
    )


def _explain(error):
    """What to do about the error, if we know."""
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 401:
            return f"The server rejected the API key. Check it in {CONFIGURE_HINT}."
        if error.code == 404:
            return "Nothing was found at this address. Check the server URL in Configure."
        if error.code == 409:
            return "The server's copy changed during this sync. Sync again."
        return "The server returned an error."
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, ConnectionRefusedError):
            return "The server isn't running. Start it with: uv run rusuban"
        return "Couldn't reach the server."
    return "Something went wrong."


def _detail(error):
    """The error itself, with whatever the server said about it."""
    if not isinstance(error, urllib.error.HTTPError):
        return f"{type(error).__name__}: {error}"
    try:
        body = error.read(500).decode(errors="replace").strip()
    except OSError:
        body = ""
    return f"HTTP {error.code} {error.reason}" + (f"\n{body}" if body else "")


def _describe(error):
    lines = [_explain(error), ""]
    # unset if the error didn't come from a request
    endpoint = getattr(error, "endpoint", None)
    if endpoint:
        lines.append(endpoint)
    lines.append(_detail(error))
    return "\n".join(lines)


def _summary(result):
    totals = {
        key: sum(counts[key] for counts in result["counts"].values())
        for key in ("added", "updated", "deleted")
    }
    changes = ", ".join(f"{count:,} {key}" for key, count in totals.items())
    return f"{'Full' if result['full'] else 'Delta'} sync: {changes}"


def _record_sync(result):
    mw.pm.profile[LAST_SYNCED] = {
        "at": datetime.now().timestamp(),
        "summary": _summary(result),
    }


def last_synced_label():
    entry = mw.pm.profile.get(LAST_SYNCED)
    if not entry:
        return "Last synced: never"
    when = datetime.fromtimestamp(entry["at"])
    time = f"{when.hour % 12 or 12}:{when:%M}{'am' if when.hour < 12 else 'pm'}"
    if when.date() != datetime.now().date():
        time = f"{when.day} {when:%b}, {time}"
    return f"Last synced {time}"


def last_result_label():
    return mw.pm.profile.get(LAST_SYNCED, {}).get("summary", "")


def _wait_for(task):
    """Run task off the main thread, and wait for it without freezing the window."""
    loop = QEventLoop()
    done = []

    def on_done(future):
        done.append(future)
        loop.quit()

    mw.taskman.run_in_background(task, on_done)
    if not done:
        loop.exec()
    return done[0].result()


def _sync():
    """Send changes, behind a progress window. None if there was nothing safe to send.

    The hook mustn't return early: on quit, Anki closes the collection next.
    """
    url, token = _server()
    col = mw.col
    excluded = mw.pm.profile.get(EXCLUDED, [])

    def read():
        return export.read(col, _request(url, token)["bookmark"], excluded)

    # joins Anki's own sync progress window if that's still open
    mw.progress.start(label="Rusuban: checking for changes...", immediate=True)
    try:
        payload = _wait_for(read)
        if payload is None:
            return None
        mode = "full" if payload["full"] else "delta"
        mw.progress.update(label=f"Rusuban: {mode} sync")
        return _wait_for(lambda: _request(url, token, payload, timeout=60))
    finally:
        mw.progress.finish()


def after_sync():
    global _manual
    manual, _manual = _manual, False
    if mw.col is None:
        return
    if not _server()[1]:
        _fail(f"This profile has no API key. Set one in {CONFIGURE_HINT}.")
        return
    try:
        result = _sync()
    except Exception as error:
        _fail(_describe(error))
        return
    if result is None:
        _report("Rusuban skipped: the AnkiWeb sync didn't finish.", manual)
        return
    # success is only noted in the menu
    _record_sync(result)


def sync_both():
    global _manual
    if mw.media_syncer.is_syncing():
        tooltip("Anki is still syncing media. Try again when it finishes.")
        return
    _manual = True
    mw.on_sync_button_clicked()


def _listen(url, token, stop):
    """Long poll the queue until stopped. Runs on its own thread, and fails silently."""
    version = ""
    while not stop.is_set():
        try:
            reply = _request(f"{url}?since={version}", token, timeout=WAIT_TIMEOUT)
            version, count = reply["version"], len(reply["ids"])
        except Exception:
            stop.wait(RETRY_SECONDS)
            continue
        if not stop.is_set():
            mw.taskman.run_on_main(lambda count=count: _show_pending(count, stop))


def _show_pending(count, stop):
    global _pending
    if stop.is_set() or count == _pending:
        return
    _pending = count
    mw.toolbar.draw()


def stop_listening():
    global _pending
    _stop.set()
    _pending = 0


def start_listening():
    """(Re)start the listener for this profile's server and key."""
    global _stop
    stop_listening()
    _stop = threading.Event()
    url, token = _server()
    if token:
        url = url.removesuffix("/sync") + "/changes/wait"
        threading.Thread(target=_listen, args=(url, token, _stop), daemon=True).start()
    mw.toolbar.draw()


def _explain_pending():
    tooltip(
        f"Changes waiting on the Rusuban server: {_pending}. This add-on can't apply them yet.",
        parent=mw,
    )


def _add_toolbar_link(links, toolbar):
    if _pending:
        links.append(
            toolbar.create_link("rusuban", f"Rusuban ({_pending})", _explain_pending, id="rusuban")
        )


def configure():
    config = mw.addonManager.getConfig(__name__)
    old_key = mw.pm.profile.get(TOKEN, "")
    values = settings_dialog.ask(
        mw, mw.col, config["server_url"], old_key, mw.pm.profile.get(EXCLUDED, [])
    )
    if values is None:
        return
    server_url, key, excluded = values
    if server_url and server_url != config["server_url"]:
        # shared by all profiles, unlike the rest
        mw.addonManager.writeConfig(__name__, config | {"server_url": server_url})
    if key != old_key:
        mw.pm.profile[TOKEN] = key
        # a different key has its own mirror, which hasn't had this sync
        mw.pm.profile.pop(LAST_SYNCED, None)
    mw.pm.profile[EXCLUDED] = excluded
    mw.pm.save()
    start_listening()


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

    outcome = QAction("", mw)
    outcome.setEnabled(False)
    menu.insertAction(sync, outcome)

    def refresh():
        last.setText(last_synced_label())
        summary = last_result_label()
        outcome.setText(summary)
        outcome.setVisible(bool(summary))

    qconnect(menu.aboutToShow, refresh)


gui_hooks.sync_did_finish.append(after_sync)
gui_hooks.profile_did_open.append(start_listening)
gui_hooks.profile_will_close.append(stop_listening)
gui_hooks.top_toolbar_did_init_links.append(_add_toolbar_link)
_setup_menu()
