"""WP7: runtime widget specs (WSPEC) and the widgets on the stage (WIDGET) on mb-live (moto): inline specs validated and stored,
state with the operation cap, owner-scoped spec reads, the review lifecycle, lifecycle listing through GSI2 (design C3 §4.2, §4.6, §4.9)."""
from __future__ import annotations

import uuid

import pytest
from wp7_support import ALICE, cmd, items, join, live_table, started, store  # noqa: F401

from mathbank_rest import widgets
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed

SPEC = widgets.compose("power of a point")["spec"]


HIGHLIGHT = [{"op": "HIGHLIGHT", "targets": ["P"]}]


def show(store, sid, **payload):
    out = cmd(store, sid, "SHOW_WIDGET", payload=payload if "widget_spec_id" in payload else {"spec": SPEC, **payload})
    assert out["status"] == "ACCEPTED", out
    return out["event"]["payload"]


def test_showing_an_inline_spec_stores_a_wspec_and_makes_the_widget_authoritative_state(store):
    sid = started(store)
    shown = show(store, sid, widget_instance_id="w-1")
    spec_item = ddb.get_item("live", f"WSPEC#{shown['widget_spec_id']}", "META")
    assert spec_item["lifecycle"] == "SHOWN" and spec_item["GSI2PK"] == "WSPEC_LC#SHOWN" and spec_item["live_session_id"] == sid
    assert spec_item["source_type"] == "INSTRUCTOR_CREATED" and spec_item["created_by"] == ALICE
    widget = ddb.get_item("live", f"SESSION#{sid}", "WIDGET#w-1")
    assert widget["visible"] is True and widget["state_version"] == 1 and widget["widget_spec_id"] == shown["widget_spec_id"]
    snap = store.get_snapshot(sid)
    assert [w["widget_instance_id"] for w in snap["widgets"]] == ["w-1"] and snap["widgets"][0]["spec"]["widget_type"] == SPEC["widget_type"]
    assert "stage" not in items(sid, "META")[0]                                # META keeps no widget state any more
    again = show(store, sid, widget_instance_id="w-1", widget_spec_id=shown["widget_spec_id"])
    assert again["widget_spec_id"] == shown["widget_spec_id"]
    assert ddb.get_item("live", f"SESSION#{sid}", "WIDGET#w-1")["state_version"] == 2


def test_an_invalid_spec_is_a_422_and_stores_nothing(store):
    sid = started(store)
    out = cmd(store, sid, "SHOW_WIDGET", payload={"spec": {"widget_type": "NOPE"}})
    assert out["status"] == "REJECTED" and out["error"]["code"] == "WIDGET_INVALID"
    assert not items(sid, "WIDGET#")
    assert cmd(store, sid, "SHOW_WIDGET", payload={"widget_spec_id": str(uuid.uuid4())})["error"]["code"] == "WIDGET_NOT_FOUND"


def test_update_and_hide_follow_the_state_version(store):
    sid = started(store)
    show(store, sid, widget_instance_id="w-1")
    updated = cmd(store, sid, "UPDATE_WIDGET", payload={"widget_instance_id": "w-1", "operations": HIGHLIGHT, "state": {"step": 2}})
    assert updated["status"] == "ACCEPTED"
    w = ddb.get_item("live", f"SESSION#{sid}", "WIDGET#w-1")
    assert w["state_version"] == 2 and w["version"] == 2 and w["state"] == {"step": 2, "operations": HIGHLIGHT}
    bad = cmd(store, sid, "UPDATE_WIDGET", payload={"widget_instance_id": "w-1", "operations": [{"op": "HIGHLIGHT", "targets": ["nope"]}]})
    assert bad["error"]["code"] == "WIDGET_OPERATIONS_INVALID"
    assert cmd(store, sid, "UPDATE_WIDGET", payload={"widget_instance_id": "nope"})["error"]["code"] == "WIDGET_INSTANCE_NOT_FOUND"
    hidden = cmd(store, sid, "HIDE_WIDGET", payload={"widget_instance_id": "w-1"})
    assert hidden["status"] == "ACCEPTED" and ddb.get_item("live", f"SESSION#{sid}", "WIDGET#w-1")["visible"] is False
    assert store.get_snapshot(sid)["widgets"] == []
    assert cmd(store, sid, "HIDE_WIDGET", payload={"widget_instance_id": "w-1"})["error"]["code"] == "WIDGET_INSTANCE_NOT_FOUND"
    assert cmd(store, sid, "UPDATE_WIDGET", payload={"widget_instance_id": "w-1"})["error"]["code"] == "WIDGET_INSTANCE_NOT_FOUND"


def test_a_widget_keeps_at_most_500_operations(store):
    sid = started(store)
    show(store, sid, widget_instance_id="w-2")
    for _ in range(5):
        assert cmd(store, sid, "UPDATE_WIDGET", payload={"widget_instance_id": "w-2", "operations": HIGHLIGHT * 100})["status"] == "ACCEPTED"
    widget = typed.require(M.WidgetItem, f"SESSION#{sid}", "WIDGET#w-2")
    assert len(widget.resolve("state")["operations"]) == 500 and widget.ref("state") is not None      # large state lives in S3
    over = cmd(store, sid, "UPDATE_WIDGET", payload={"widget_instance_id": "w-2", "operations": HIGHLIGHT})
    assert over["status"] == "REJECTED" and (over["error"]["http_status"], over["error"]["code"]) == (413, "WIDGET_STATE_TOO_LARGE")


def test_spec_reads_are_owner_scoped(store):
    sid = started(store)
    other = started(store, title="Other")
    st, pid = join(store, sid)
    outsider, _ = join(store, other)
    spec_id = show(store, sid)["widget_spec_id"]
    staff = store.get_widget_spec(spec_id, "ADMIN")
    assert staff["created_by"] == ALICE and staff["live_session_id"] == sid
    mine = store.get_widget_spec(spec_id, "STUDENT", st)
    assert mine["widget_spec_id"] == spec_id and not {"created_by", "reviewed_by", "reviewed_at"} & mine.keys()
    with pytest.raises(LiveError) as e:
        store.get_widget_spec(spec_id, "STUDENT", outsider)
    assert (e.value.status_code, e.value.code) == (403, "WIDGET_FORBIDDEN")
    with pytest.raises(LiveError) as e:
        store.get_widget_spec(spec_id, "STUDENT", str(uuid.uuid4()))
    assert e.value.status_code == 403
    with pytest.raises(LiveError) as e:
        store.get_widget_spec(str(uuid.uuid4()), "ADMIN")
    assert e.value.status_code == 404
    cmd(store, sid, "REMOVE_PARTICIPANT", payload={"participant_id": pid})
    with pytest.raises(LiveError):
        store.get_widget_spec(spec_id, "STUDENT", st)


def test_stored_specs_expire_or_belong_to_their_session(store):
    sid = started(store)
    free = store.store_widget_spec(SPEC, "INSTRUCTOR_CREATED", ALICE)
    mine = store.store_widget_spec(SPEC, "LIVE_AGENT_CREATED", "agent:mathbank_tutor", sid)
    assert ddb.get_item("live", f"WSPEC#{free['widget_spec_id']}", "META")["ttl"] > 0            # sessionless: 30 days
    assert "ttl" not in ddb.get_item("live", f"WSPEC#{mine['widget_spec_id']}", "META")          # session-scoped: the archiver sets it
    with pytest.raises(LiveError) as e:
        store.store_widget_spec(SPEC, "INSTRUCTOR_CREATED", ALICE, str(uuid.uuid4()))
    assert e.value.code == "SESSION_NOT_FOUND"
    static = dict(SPEC, persistence="STATIC")
    stored = store.store_widget_spec(static, "INSTRUCTOR_CREATED", ALICE)
    raw = ddb.get_item("live", f"WSPEC#{stored['widget_spec_id']}", "META")
    assert raw["persistence"] == "SESSION" and raw["lifecycle"] == "VALIDATED"                  # never a library row from a live path


def test_review_lifecycle_and_listing_through_gsi2(store):
    spec_id = store.store_widget_spec(SPEC, "INSTRUCTOR_CREATED", ALICE)["widget_spec_id"]
    assert [s["widget_spec_id"] for s in store.list_widget_specs("VALIDATED")] == [spec_id]
    with pytest.raises(LiveError) as e:
        store.review_widget_spec(spec_id, "PROMOTE", "staff:1")
    assert e.value.code == "NOT_A_CANDIDATE"
    assert store.review_widget_spec(spec_id, "NOMINATE", "staff:1") == {"widget_spec_id": spec_id, "lifecycle": "PROMOTION_CANDIDATE",
                                                                       "persistence": "unchanged"}
    raw = ddb.get_item("live", f"WSPEC#{spec_id}", "META")
    assert raw["reviewed_by"] == "staff:1" and "ttl" not in raw and raw["GSI2PK"] == "WSPEC_LC#PROMOTION_CANDIDATE"
    assert store.list_widget_specs("VALIDATED") == [] and len(store.list_widget_specs("PROMOTION_CANDIDATE")) == 1
    with pytest.raises(LiveError) as e:
        store.review_widget_spec(spec_id, "NOMINATE", "staff:1")
    assert e.value.code == "ALREADY_REVIEWED"
    promoted = store.review_widget_spec(spec_id, "PROMOTE", "staff:2")
    assert promoted["lifecycle"] == "PROMOTED_TO_TEMPLATE" and promoted["persistence"] == "STATIC"
    with pytest.raises(LiveError) as e:
        store.review_widget_spec(spec_id, "REJECT", "staff:2")
    assert e.value.code == "INVALID_TRANSITION"
    other = store.store_widget_spec(SPEC, "INSTRUCTOR_CREATED", ALICE)["widget_spec_id"]
    assert store.review_widget_spec(other, "REJECT", "staff:3")["lifecycle"] == "REJECTED"
    assert {s["widget_spec_id"] for s in store.list_widget_specs(None, "STATIC")} == {spec_id}
    assert len(store.list_widget_specs(None, None, 10)) == 2
    assert cmd(store, started(store), "SHOW_WIDGET", payload={"widget_spec_id": other})["error"]["code"] == "WIDGET_NOT_FOUND"


def test_validation_uses_the_store_reference_checker(store):
    assert store.get_widget_validation(SPEC)["valid"] is True
    bad = store.get_widget_validation({"widget_type": "NOPE"})
    assert bad["valid"] is False and bad["errors"]
