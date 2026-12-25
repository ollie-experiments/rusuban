"""suggest_changes: what the view is given, and that only sent items get queued."""

import pytest

from rusuban import changes, suggest
from rusuban.server import VIEW_URI
from test_changes import note_id, synced  # noqa: F401  (fixtures)
from test_sync import push, setup, sync_endpoint  # noqa: F401  (fixtures)


def propose(desk, session_id="new_session"):
    nid = note_id(desk)
    return suggest.suggest_changes(
        [
            suggest.Edit(action="edit", note_id=nid, front="new <b>front</b>", reason="clearer"),
            suggest.Create(action="create", notetype="basic", deck="default", front="made"),
        ],
        session_id,
    ).structured_content


def test_only_sent_suggestions_are_queued(synced):
    desk, _ = synced
    result = propose(desk)
    edit, new = result["items"]
    assert (edit["old"], edit["deck"], edit["note_front"]) == ({"front": "first"}, "Default", "first")
    assert (edit["reason"], new["reason"]) == ("clearer", None)
    assert (new["notetype"], new["deck"]) == ("Basic", "Default")
    batch = result["batch_id"]
    assert changes.list_pending_changes()["total"] == 0
    sent = suggest.send_suggestions(batch, [1])
    assert sent == {"status": "sent", "sent": [1]}
    assert suggest.send_suggestions(batch, [0]) == sent  # repeats change nothing
    assert suggest.get_suggestion_status(batch) == sent
    [queued] = changes.list_pending_changes()["changes"]
    assert (queued["kind"], queued["data"]["front"]) == ("create", "made")


def in_session(desk):
    first = propose(desk)
    second = propose(desk, session_id=first["session_id"])
    assert second["session_id"] == first["session_id"]
    return first["batch_id"], second["batch_id"]


def test_replaced_and_bad_sends_are_refused(synced):
    desk, _ = synced
    old = propose(desk)["batch_id"]
    new = propose(desk)["batch_id"]
    assert suggest.get_suggestion_status(old) == {"status": "open"}  # another session
    old, new = in_session(desk)
    assert suggest.get_suggestion_status(old) == {"status": "replaced"}
    new = propose(desk)["batch_id"]
    for batch, ids, message in [
        (old, [0], "replaced"),
        (new, [], "Choose"),
        (new, [7], "Choose"),
        ("gone", [0], "expired"),
    ]:
        with pytest.raises(ValueError, match=message):
            suggest.send_suggestions(batch, ids)
    assert suggest.get_suggestion_status(new) == {"status": "open"}


def test_rejected_suggestions_cannot_be_sent(synced):
    desk, _ = synced
    batch = propose(desk)["batch_id"]
    assert suggest.reject_suggestions(batch) == {"status": "rejected"}
    assert suggest.get_suggestion_status(batch) == {"status": "rejected"}
    with pytest.raises(ValueError, match="rejected"):
        suggest.send_suggestions(batch, [0])


def test_newer_sets_keep_sent_and_rejected_states(synced):
    desk, _ = synced
    first = propose(desk)
    same = {"session_id": first["session_id"]}
    suggest.reject_suggestions(first["batch_id"])
    second = propose(desk, **same)["batch_id"]
    suggest.send_suggestions(second, [0])
    propose(desk, **same)
    assert suggest.get_suggestion_status(first["batch_id"]) == {"status": "rejected"}
    assert suggest.get_suggestion_status(second) == {"status": "sent", "sent": [0]}


def test_rejecting_a_forgotten_batch_succeeds(synced):
    assert suggest.reject_suggestions("gone") == {"status": "rejected"}


def test_made_up_sessions_are_refused(synced):
    desk, _ = synced
    with pytest.raises(ValueError, match="new_session"):
        propose(desk, "invented")


def test_bad_suggestions_are_refused(synced):
    desk, _ = synced
    nid = note_id(desk)
    for item, message in [
        (suggest.Edit(action="edit", note_id=nid, front="first"), "Same as"),
        (suggest.Unsuspend(action="unsuspend", note_id=nid), "isn't suspended"),
    ]:
        with pytest.raises(ValueError, match=f"Change 1: .*{message}"):
            suggest.suggest_changes([item], "new_session")
    assert changes.list_pending_changes()["total"] == 0


def test_view_is_served_and_app_tools_are_hidden(synced):
    _, client = synced

    def rpc(method, params):
        headers = {"accept": "application/json, text/event-stream"}
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return client.post("/mcp", json=body, headers=headers).json()["result"]

    tools = {t["name"]: t for t in rpc("tools/list", {})["tools"]}
    assert tools["suggest_changes"]["_meta"]["ui"] == {"resourceUri": VIEW_URI}
    for name in ("send_suggestions", "reject_suggestions", "get_suggestion_status"):
        assert tools[name]["_meta"]["ui"] == {"visibility": ["app"]}
    [view] = rpc("resources/read", {"uri": VIEW_URI})["contents"]
    assert view["mimeType"] == "text/html;profile=mcp-app"
    assert "ui/initialize" in view["text"]
    result = rpc("tools/call", {"name": "suggest_changes", "arguments": {"changes": [
        {"action": "create", "notetype": "Basic", "deck": "Default", "front": "x"},
    ], "session_id": "new_session"}})
    assert result["structuredContent"]["items"][0]["front"] == "x", result


def test_suspension_can_accompany_an_edit(synced):
    desk, _ = synced
    nid = note_id(desk)
    edit = suggest.Edit(action="edit", note_id=nid, front="x")
    suspend = suggest.Suspend(action="suspend", note_id=nid)
    result = suggest.suggest_changes([edit, suspend], "new_session").structured_content
    assert [(i["action"], i["note_id"]) for i in result["items"]] == [("edit", nid), ("suspend", nid)]
    with pytest.raises(ValueError, match="Change 2: .*already has this action"):
        suggest.suggest_changes([edit, edit], "new_session")
    assert changes.list_pending_changes()["total"] == 0


def test_title_reaches_the_view(synced):
    create = suggest.Create(action="create", notetype="basic", deck="default", front="made")
    result = suggest.suggest_changes([create], "new_session", " Renal ")
    assert result.structured_content["title"] == "Renal"
    with pytest.raises(ValueError, match="1 to 3 words"):
        suggest.suggest_changes([create], "new_session", "one two three four")


def test_sending_queues_edits_and_suspensions_under_the_title(synced):
    desk, _ = synced
    nid = note_id(desk)
    edit = suggest.Edit(action="edit", note_id=nid, front="x")
    suspend = suggest.Suspend(action="suspend", note_id=nid)
    batch = suggest.suggest_changes([edit, suspend], "new_session", "Renal").structured_content
    suggest.send_suggestions(batch["batch_id"], [0, 1])
    queued = changes.list_pending_changes()["changes"]
    assert [(c["kind"], c["title"]) for c in queued] == [("edit", "Renal"), ("suspend", "Renal")]
    assert queued[0]["base"] == {"front": "first"}


def test_changed_notes_are_queued_as_stale(synced):
    desk, client = synced
    nid = note_id(desk)
    edit = suggest.Edit(action="edit", note_id=nid, front="x")
    suspend = suggest.Suspend(action="suspend", note_id=nid)
    batch = suggest.suggest_changes([edit, suspend], "new_session").structured_content["batch_id"]
    note = desk.col.get_note(nid)
    note["Front"] = "rewritten"
    desk.col.update_note(note)
    desk.col.sched.suspend_cards(note.card_ids())
    desk.sync()
    push(desk, client)
    assert suggest.send_suggestions(batch, [0, 1])["status"] == "sent"
    queued = changes.list_pending_changes()["changes"]
    assert [c["kind"] for c in queued] == ["edit", "suspend"]
    assert (queued[0]["base"], queued[0]["stale"]) == ({"front": "first"}, True)


def test_sending_is_all_or_nothing_if_a_note_is_gone(synced):
    desk, client = synced
    nid = note_id(desk)
    create = suggest.Create(action="create", notetype="Basic", deck="Default", front="made")
    edit = suggest.Edit(action="edit", note_id=nid, front="x")
    batch = suggest.suggest_changes([create, edit], "new_session").structured_content["batch_id"]
    desk.col.remove_notes([nid])
    desk.sync()
    push(desk, client)
    with pytest.raises(ValueError, match="No note"):
        suggest.send_suggestions(batch, [0, 1])
    assert changes.list_pending_changes()["total"] == 0
    assert suggest.get_suggestion_status(batch) == {"status": "open"}


def test_sending_keeps_reasons(synced):
    desk, _ = synced
    nid = note_id(desk)
    edit = suggest.Edit(action="edit", note_id=nid, front="new front", reason="clearer")
    sent = suggest.suggest_changes([edit], suggest.NEW_SESSION).structured_content
    suggest.send_suggestions(sent["batch_id"], [0])
    (queued,) = changes.list_pending_changes()["changes"]
    assert (queued["reason"], queued["revision"]) == ("clearer", 1)
