"""Runs the add-on's sync hook with Anki's GUI stubbed out, against a live server."""

import importlib.util
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import uvicorn
from anki.collection import Collection

from rusuban import changes, server as rusuban_server, store
from rusuban.server import create_app

ADDON = Path(__file__).parents[2] / "addon"


@pytest.fixture
def addon(monkeypatch):
    for name in ("aqt", "aqt.qt", "aqt.theme", "aqt.utils"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    spec = importlib.util.spec_from_file_location(
        "rusuban_addon", ADDON / "__init__.py", submodule_search_locations=[str(ADDON)]
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "rusuban_addon", module)
    spec.loader.exec_module(module)
    return module


def run_now(task, on_done):
    """Stands in for Anki's task manager, using a real worker thread."""
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(task)
    on_done(future)


def test_hook_uploads_and_reports(addon, tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("RUSUBAN_TOKEN", "test-token")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(), port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)

    col = Collection(str(tmp_path / "c.anki2"))
    col.db.execute("update col set ls = scm")  # as if already synced
    config = {"server_url": f"http://127.0.0.1:{port}"}
    addon.mw = SimpleNamespace(
        col=col,
        pm=SimpleNamespace(profile={}),
        addonManager=SimpleNamespace(
            getConfig=lambda _: config
        ),
        taskman=SimpleNamespace(run_on_main=lambda f: f(), run_in_background=run_now),
        progress=MagicMock(),
    )
    messages = []
    monkeypatch.setattr(addon, "_report", lambda message, manual: messages.append(message))
    monkeypatch.setattr(addon, "_fail", messages.append)
    try:
        addon.after_sync()  # no key yet
        addon.mw.pm.profile[addon.TOKEN] = "wrong"
        addon.after_sync()
        addon.mw.pm.profile[addon.TOKEN] = "test-token"
        addon.after_sync()
        first = addon.last_result_label()
        addon.after_sync()
    finally:
        server.should_exit = True
    assert "no API key" in messages[0]
    assert "rejected the API key" in messages[1]
    assert f"GET http://127.0.0.1:{port}/sync\nHTTP 401 Unauthorized" in messages[1]
    assert len(messages) == 2  # successful syncs show nothing
    assert first.startswith("Full sync: ")
    assert addon.last_result_label() == "Delta sync: 0 added, 0 updated, 0 deleted"
    labels = [c.kwargs["label"] for c in addon.mw.progress.update.call_args_list]
    assert labels == ["Rusuban: full sync", "Rusuban: delta sync"]
    with store.account_for("test-token"):
        assert store.bookmark() is not None
    assert addon.last_synced_label().startswith("Last synced ")
    addon.mw.pm.profile = {}  # another profile
    assert addon.last_synced_label() == "Last synced: never"


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_listener_keeps_the_pending_count(addon, tmp_path, monkeypatch):
    monkeypatch.setenv("RUSUBAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RUSUBAN_TOKEN", "test-token")
    monkeypatch.setattr(rusuban_server, "WAIT_SECONDS", 1)
    monkeypatch.setattr(rusuban_server, "WAIT_INTERVAL", 0.05)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(), port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    wait_until(lambda: server.started)
    with store.account_for("test-token"):
        store.apply({
            "full": True, "bookmark": {"usn": 0, "scm": 0}, "rollover": 4, "notes": [],
            "cards": [], "revlog": [], "decks": [[1, "Default", 0, 0, None]],
            "notetypes": [[1, "Basic"]], "deleted": {"cards": [], "notes": []},
        })

    config = {"server_url": f"http://127.0.0.1:{port}"}
    addon.mw = SimpleNamespace(
        pm=SimpleNamespace(profile={addon.TOKEN: "test-token"}),
        addonManager=SimpleNamespace(getConfig=lambda _: config),
        taskman=SimpleNamespace(run_on_main=lambda f: f()),
        toolbar=MagicMock(),
    )
    try:
        addon.start_listening()
        with store.account_for("test-token"):
            queued = changes.create_note("Basic", "Default", "made")
        wait_until(lambda: addon._pending == 1)
        links = []
        addon._add_toolbar_link(links, MagicMock())
        assert len(links) == 1
        with store.account_for("test-token"):
            changes.discard_pending_change(queued["id"])
        wait_until(lambda: addon._pending == 0)
    finally:
        addon.stop_listening()
        server.should_exit = True


def test_hook_explains_a_stopped_server(addon, monkeypatch):
    addon.mw = SimpleNamespace(
        col=object(),
        pm=SimpleNamespace(profile={"rusubanToken": "test-token"}),
        addonManager=SimpleNamespace(getConfig=lambda _: {"server_url": "http://127.0.0.1:1"}),
        taskman=SimpleNamespace(run_in_background=run_now),
        progress=MagicMock(),
    )
    messages = []
    monkeypatch.setattr(addon, "_fail", messages.append)
    addon.after_sync()
    assert "isn't running" in messages[0]
    assert "GET http://127.0.0.1:1/sync\nURLError: " in messages[0]
