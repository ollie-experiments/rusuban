"""The suggest_changes demo: what the view is given, and that nothing gets queued."""

import pytest

from rusuban import changes, suggest
from rusuban.server import VIEW_URI
from test_changes import note_id, synced  # noqa: F401  (fixtures)
from test_sync import setup, sync_endpoint  # noqa: F401  (fixtures)


def propose(desk, **extra):
    nid = note_id(desk)
    return suggest.suggest_changes(
        [
            suggest.Edit(action="edit", note_id=nid, front="new <b>front</b>", reason="clearer"),
            suggest.Create(action="create", notetype="basic", deck="default", front="made"),
        ],
        **extra,
    ).structured_content


def test_suggestions_show_current_values_and_queue_nothing(synced):
    desk, _ = synced
    result = propose(desk)
    edit, new = result["items"]
    assert (edit["old"], edit["deck"], edit["reason"]) == ({"front": "first"}, "Default", "clearer")
    assert (new["notetype"], new["deck"]) == ("Basic", "Default")
    batch = result["batch_id"]
    sent = suggest.send_suggestions(batch, [1])
    assert sent == {"status": "sent", "sent": [1]}
    assert suggest.send_suggestions(batch, [0]) == sent  # repeats change nothing
    assert suggest.get_suggestion_status(batch) == sent
    assert changes.list_pending_changes()["total"] == 0


def test_replaced_and_bad_sends_are_refused(synced):
    desk, _ = synced
    old = propose(desk)["batch_id"]
    new = propose(desk, replaces=old)["batch_id"]
    assert suggest.get_suggestion_status(old) == {"status": "replaced"}
    for batch, ids, message in [
        (old, [0], "replaced"),
        (new, [], "Choose"),
        (new, [7], "Choose"),
        ("gone", [0], "expired"),
    ]:
        with pytest.raises(ValueError, match=message):
            suggest.send_suggestions(batch, ids)
    assert suggest.get_suggestion_status(new) == {"status": "open"}


def test_bad_suggestions_are_refused(synced):
    desk, _ = synced
    nid = note_id(desk)
    for item, message in [
        (suggest.Edit(action="edit", note_id=nid, front="first"), "Same as"),
        (suggest.Unsuspend(action="unsuspend", note_id=nid), "isn't suspended"),
    ]:
        with pytest.raises(ValueError, match=f"Change 1: .*{message}"):
            suggest.suggest_changes([item])
    assert changes.list_pending_changes()["total"] == 0


def test_view_is_served_and_app_tools_are_hidden(synced):
    _, client = synced

    def rpc(method, params):
        headers = {"accept": "application/json, text/event-stream"}
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return client.post("/mcp", json=body, headers=headers).json()["result"]

    tools = {t["name"]: t for t in rpc("tools/list", {})["tools"]}
    assert tools["suggest_changes"]["_meta"]["ui"] == {"resourceUri": VIEW_URI}
    for name in ("send_suggestions", "get_suggestion_status"):
        assert tools[name]["_meta"]["ui"] == {"visibility": ["app"]}
    [view] = rpc("resources/read", {"uri": VIEW_URI})["contents"]
    assert view["mimeType"] == "text/html;profile=mcp-app"
    assert "ui/initialize" in view["text"]
    result = rpc("tools/call", {"name": "suggest_changes", "arguments": {"changes": [
        {"action": "create", "notetype": "Basic", "deck": "Default", "front": "x"},
    ]}})
    assert result["structuredContent"]["items"][0]["front"] == "x", result
