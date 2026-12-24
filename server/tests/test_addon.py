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

from rusuban import store
from rusuban.server import create_app

ADDON = Path(__file__).parents[2] / "addon"


@pytest.fixture
def addon(monkeypatch, tmp_path):
    for name in ("aqt", "aqt.addons", "aqt.qt", "aqt.utils"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    spec = importlib.util.spec_from_file_location(
        "rusuban_addon", ADDON / "__init__.py", submodule_search_locations=[str(ADDON)]
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "rusuban_addon", module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "LAST_SYNCED", tmp_path / "user_files" / "last.json")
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
        pm=SimpleNamespace(name="My Profile"),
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
        addon.after_sync()  # no token configured yet
        config["token"] = "test-token"
        addon.after_sync()
        first = addon.last_result_label("My Profile")
        addon.after_sync()
    finally:
        server.should_exit = True
    assert "rejected the token" in messages[0]
    assert len(messages) == 1  # successful syncs show nothing
    assert first.startswith("Full sync: ")
    assert addon.last_result_label("My Profile") == "Delta sync: 0 added, 0 updated, 0 deleted"
    labels = [c.kwargs["label"] for c in addon.mw.progress.update.call_args_list]
    assert labels == ["Rusuban: full sync", "Rusuban: delta sync"]
    assert store.profiles() == ["My Profile"]
    assert addon.last_synced_label("My Profile").startswith("Last synced ")
    assert addon.last_synced_label("Other") == "Last synced: never"


def test_hook_explains_a_stopped_server(addon, monkeypatch):
    addon.mw = SimpleNamespace(
        col=object(),
        pm=SimpleNamespace(name="p"),
        addonManager=SimpleNamespace(getConfig=lambda _: {"server_url": "http://127.0.0.1:1"}),
        taskman=SimpleNamespace(run_in_background=run_now),
        progress=MagicMock(),
    )
    messages = []
    monkeypatch.setattr(addon, "_fail", messages.append)
    addon.after_sync()
    assert "isn't running" in messages[0]
