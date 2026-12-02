"""WP7: presentation plans and the admin chat on mb-live (moto) (design C3 §4.8; AUT-F01..F03, AUT-S01..S03, AUT-S06, AUT-S07)."""
from __future__ import annotations

import uuid

import pytest
from wp7_support import ALICE, items, live_table, race_once, store

from mathbank_rest.authoring import AuthoringError
from mathbank_rest.stores import ddb

BODY = {"title": "Power of a point", "course_limit_seconds": 1500, "hard_limit": False,
        "topics": [{"title": "Secants", "planned_seconds": 600}, {"title": "Chords", "planned_seconds": 600, "required": False}]}


def err(call, status, code):
    with pytest.raises(AuthoringError) as e:
        call()
    assert (e.value.status_code, e.value.code) == (status, code), e.value
    return e.value


def approved(store, **over) -> dict:
    plan = store.create_plan({**BODY, **over}, "staff:ann")
    return store.approve_plan(plan["plan_id"], "staff:ann")


def test_create_writes_the_plan_and_its_uniqueness_sentinels(store):
    plan = store.create_plan(BODY, "staff:ann")
    key = plan["plan_key"]
    assert plan["status"] == "DRAFT" and plan["version"] == 1 and plan["revision"] == 1 and plan["created_by"] == "staff:ann"
    assert [t["ordinal"] for t in plan["topics"]] == [0, 1] and all(t["topic_id"] for t in plan["topics"])
    assert plan["timing"]["slack_seconds"] == 300
    assert ddb.get_item("live", f"PLANKEY#{key}", "COUNTER")["max_version"] == 1
    assert ddb.get_item("live", f"PLANKEY#{key}", "EDITABLE")["plan_id"] == plan["plan_id"]
    raw = ddb.get_item("live", f"PLAN#{plan['plan_id']}", "META")
    assert raw["GSI1PK"] == f"PLANKEY#{key}" and raw["GSI1SK"] == "V#000001" and raw["GSI2PK"] == "PLANS"
    err(lambda: store.create_plan({**BODY, "plan_key": key}, "staff:ann"), 409, "PLAN_KEY_EXISTS")
    err(lambda: store.create_plan({**BODY, "topics": []}, "staff:ann"), 422, "INVALID_PLAN")
    err(lambda: store.get_plan(str(uuid.uuid4())), 404, "NOT_FOUND")


def test_edits_are_optimistic_on_revision_and_approval_drops_back_to_draft(store):
    plan = store.create_plan(BODY, "staff:ann")
    pid = plan["plan_id"]
    edited = store.update_plan_timing(pid, {"course_limit_seconds": 1800}, expected_revision=1)
    assert edited["revision"] == 2 and edited["course_limit_seconds"] == 1800
    e = err(lambda: store.update_plan_topics(pid, [{"title": "Only", "planned_seconds": 60}], expected_revision=1), 409, "REVISION_CONFLICT")
    assert e.details["current_revision"] == 2
    topics = [{**t, "planned_seconds": 300} for t in edited["topics"]]
    assert store.update_plan_topics(pid, topics, 2)["revision"] == 3
    patched = store.update_plan(pid, {"title": "Renamed", "description": "d"}, 3)
    assert patched["title"] == "Renamed" and patched["description"] == "d" and patched["revision"] == 4
    ok = store.approve_plan(pid, "staff:bob")
    assert ok["status"] == "APPROVED" and ok["approved_by"] == "staff:bob" and ok["approved_at"] and ok["revision"] == 5
    assert store.approve_plan(pid, "staff:bob")["revision"] == 5                      # idempotent
    back = store.update_plan_timing(pid, {"hard_limit": True})
    assert back["status"] == "DRAFT" and back["approved_at"] is None and back["approved_by"] is None
    err(lambda: store.update_plan_timing(pid, {"topic_seconds": {"9": 5}}), 422, "INVALID_PLAN")
    bad = store.create_plan({**BODY, "hard_limit": True}, "staff:ann")
    over = store.update_plan_timing(bad["plan_id"], {"topic_seconds": {"0": 5000}})
    err(lambda: store.approve_plan(over["plan_id"]), 422, "INVALID_PLAN")             # over budget under a hard limit


def test_an_editor_who_lost_the_race_gets_a_revision_conflict(store, monkeypatch):
    pid = store.create_plan(BODY, "staff:ann")["plan_id"]
    rival = lambda: store.update_plan_timing(pid, {"course_limit_seconds": 2000}, expected_revision=1)   # noqa: E731
    race_once(monkeypatch, ddb, "transact", rival)             # the rival writes between our read and our write
    e = err(lambda: store.update_plan_timing(pid, {"course_limit_seconds": 2100}), 409, "REVISION_CONFLICT")
    assert e.details["current_revision"] == 2
    plan = store.get_plan(pid)
    assert plan["revision"] == 2 and plan["course_limit_seconds"] == 2000


def test_publish_supersedes_and_a_new_version_is_unique_per_key(store):
    v1 = approved(store)
    key, pk = v1["plan_key"], f"PLANKEY#{v1['plan_key']}"
    err(lambda: store.publish_plan(store.create_plan(BODY, "x")["plan_id"]), 409, "NOT_APPROVED")
    pub = store.publish_plan(v1["plan_id"], "staff:pat")
    assert pub["status"] == "PUBLISHED" and pub["published_by"] == "staff:pat" and pub["published_at"]
    assert ddb.get_item("live", pk, "PUBLISHED")["plan_id"] == v1["plan_id"] and ddb.get_item("live", pk, "EDITABLE") is None
    err(lambda: store.update_plan_timing(v1["plan_id"], {"hard_limit": True}), 409, "PLAN_IMMUTABLE")
    err(lambda: store.approve_plan(v1["plan_id"]), 409, "PLAN_IMMUTABLE")
    v2 = store.new_plan_version(v1["plan_id"], "staff:ann")
    assert v2["version"] == 2 and v2["status"] == "DRAFT" and v2["parent_plan_id"] == v1["plan_id"] and v2["plan_key"] == key
    assert [t["title"] for t in v2["topics"]] == ["Secants", "Chords"] and v2["topics"][0]["topic_id"] != v1["topics"][0]["topic_id"]
    assert store.new_plan_version(v1["plan_id"])["plan_id"] == v2["plan_id"]          # one editable version per key
    assert ddb.get_item("live", pk, "COUNTER")["max_version"] == 2
    store.approve_plan(v2["plan_id"])
    published = store.publish_plan(v2["plan_id"])
    assert published["version"] == 2 and store.get_plan(v1["plan_id"])["status"] == "SUPERSEDED"
    assert ddb.get_item("live", pk, "PUBLISHED")["plan_id"] == v2["plan_id"]
    versions = store.list_plans(10, plan_key=key)
    assert [p["version"] for p in versions] == [2, 1] and [p["status"] for p in versions] == ["PUBLISHED", "SUPERSEDED"]


def test_two_new_versions_at_once_create_exactly_one(store, monkeypatch):
    v1 = approved(store)
    store.publish_plan(v1["plan_id"])
    rival = {}
    race_once(monkeypatch, ddb, "transact", lambda: rival.update(store.new_plan_version(v1["plan_id"])))
    mine = store.new_plan_version(v1["plan_id"])
    assert rival and mine["plan_id"] == rival["plan_id"] and mine["version"] == 2
    versions = store.list_plans(10, plan_key=v1["plan_key"])
    assert sorted(p["version"] for p in versions) == [1, 2]


def test_lists_filter_by_status_title_and_key(store):
    a = store.create_plan({**BODY, "title": "Alpha circles"}, "x")
    b = approved(store, title="Beta triangles")
    assert {p["title"] for p in store.list_plans(10)} == {"Alpha circles", "Beta triangles"}
    assert [p["plan_id"] for p in store.list_plans(10, status="APPROVED")] == [b["plan_id"]]
    assert [p["plan_id"] for p in store.list_plans(10, q="CIRCLES")] == [a["plan_id"]]
    assert store.list_plans(10, plan_key=b["plan_key"])[0]["topic_count"] == 2 and "topics" not in store.list_plans(1)[0]
    assert len(store.list_plans(1)) == 1


def test_only_an_unused_draft_can_be_deleted_and_it_takes_its_chats_along(store):
    plan = store.create_plan(BODY, "x")
    chat = store.create_chat(plan["plan_id"], "staff:ann")
    store.post_chat_message(chat["chat_session_id"], "set topic 1 to 10 minutes")
    gone = store.delete_plan(plan["plan_id"])
    assert gone["deleted"] is True and gone["chats_deleted"] == 1
    err(lambda: store.get_plan(plan["plan_id"]), 404, "NOT_FOUND")
    err(lambda: store.get_chat(chat["chat_session_id"]), 404, "NOT_FOUND")
    assert ddb.get_item("live", f"PLANKEY#{plan['plan_key']}", "EDITABLE") is None and ddb.get_item("live", f"PLANKEY#{plan['plan_key']}", "COUNTER") is None
    again = store.create_plan({**BODY, "plan_key": plan["plan_key"]}, "x")             # the key is free again
    assert again["version"] == 1
    published = approved(store)
    err(lambda: store.delete_plan(published["plan_id"]), 409, "PLAN_NOT_DRAFT")
    used = store.create_plan(BODY, "x")
    ddb.client().update_item(TableName="mb-live-ut", Key={"PK": {"S": f"PLAN#{used['plan_id']}"}, "SK": {"S": "META"}},
                             UpdateExpression="SET session_count = :n", ExpressionAttributeValues={":n": {"N": "1"}})
    err(lambda: store.delete_plan(used["plan_id"]), 409, "PLAN_IN_USE")


def test_sessions_run_from_a_plan_count_against_it(store):
    draft = store.create_plan(BODY, "x")
    from mathbank_rest.live_runtime import LiveError
    with pytest.raises(LiveError) as e:
        store.create_session({"plan_id": draft["plan_id"]}, ALICE)
    assert (e.value.status_code, e.value.code) == (409, "PLAN_NOT_APPROVED")
    plan = approved(store)
    s = store.create_session({"plan_id": plan["plan_id"]}, ALICE)
    assert s["title"] == plan["title"] and [t["title"] for t in s["topics"]] == ["Secants", "Chords"] and s["plan_id"] == plan["plan_id"]
    assert s["course_limit_seconds"] == 1500
    assert store.get_plan(plan["plan_id"])["session_count"] == 1
    meta = items(s["session_id"], "META")[0]
    assert meta["plan_version"] == 1 and meta["GSI1PK"] == f"PLAN#{plan['plan_id']}"
    assert [x["session_id"] for x in store.list_plan_sessions(plan["plan_id"])] == [s["session_id"]]
    with pytest.raises(LiveError) as e:
        store.create_session({"plan_id": str(uuid.uuid4())}, ALICE)
    assert e.value.code == "PLAN_NOT_FOUND"
    err(lambda: store.delete_plan(plan["plan_id"]), 409, "PLAN_NOT_DRAFT")


def test_the_chat_proposes_patches_and_a_stale_patch_cannot_be_applied(store):
    plan = store.create_plan(BODY, "x")
    pid = plan["plan_id"]
    chat = store.create_chat(pid, "staff:ann")
    cid = chat["chat_session_id"]
    assert store.list_plan_chats(pid)[0]["chat_session_id"] == cid
    first = store.post_chat_message(cid, "set topic 1 to 5 minutes")
    assert [m["role"] for m in first["messages"]] == ["ADMIN", "ASSISTANT"] and [m["message_id"] for m in first["messages"]] == [1, 2]
    patch = first["patches"][0]
    assert patch["status"] == "PROPOSED" and patch["plan_revision"] == 1 and patch["proposer"] == "DETERMINISTIC_PARSER"
    assert first["messages"][1]["patch_id"] == patch["patch_id"] and patch["operations"][0]["op"] == "UPDATE_TOPIC_TIME"
    second = store.post_chat_message(cid, "add a poll to topic 2")
    other = second["patches"][1]
    unknown = store.post_chat_message(cid, "make it sparkle")
    assert len(unknown["patches"]) == 2 and "couldn't map" in unknown["messages"][-1]["content"]
    assert [m["message_id"] for m in store.list_chat_messages(cid, 2, 10)] == [3, 4, 5, 6]
    applied = store.decide_patch(cid, patch["patch_id"], "APPLY", "staff:bob")
    assert applied["patches"][0]["status"] == "APPLIED" and applied["patches"][0]["result_plan_id"] == pid
    now = store.get_plan(pid)
    assert now["topics"][0]["planned_seconds"] == 300 and now["revision"] == 2 and applied["messages"][-1]["role"] == "SYSTEM"
    err(lambda: store.decide_patch(cid, patch["patch_id"], "APPLY"), 409, "PATCH_DECIDED")
    e = err(lambda: store.decide_patch(cid, other["patch_id"], "APPLY"), 409, "PATCH_STALE")      # proposed against revision 1
    assert e.details == {"patch_revision": 1, "current_revision": 2}
    assert store.decide_patch(cid, other["patch_id"], "REJECT")["patches"][1]["status"] == "REJECTED"
    err(lambda: store.decide_patch(cid, str(uuid.uuid4()), "APPLY"), 404, "NOT_FOUND")
    err(lambda: store.decide_patch(cid, patch["patch_id"], "DANCE"), 409, "PATCH_DECIDED")
    assert len(store.list_patches(cid)) == 2


def test_modify_alternative_and_applying_to_a_published_plan_creates_the_next_version(store):
    v1 = approved(store)
    published = store.publish_plan(v1["plan_id"])
    chat = store.create_chat(published["plan_id"], "staff:ann")
    cid = chat["chat_session_id"]
    proposed = store.post_chat_message(cid, "set topic 1 to 7 minutes")["patches"][0]
    err(lambda: store.decide_patch(cid, proposed["patch_id"], "MODIFY"), 422, "INVALID_PATCH")
    ops = [{"op": "UPDATE_TOPIC_TIME", "target": 0, "before": 600, "after": 420}]
    out = store.decide_patch(cid, proposed["patch_id"], "MODIFY", "staff:bob", ops)
    result_id = out["patches"][0]["result_plan_id"]
    assert result_id != v1["plan_id"] and out["plan_id"] == result_id and "published version is unchanged" in out["messages"][-1]["content"]
    v2 = store.get_plan(result_id)
    assert v2["version"] == 2 and v2["status"] == "DRAFT" and v2["topics"][0]["planned_seconds"] == 420
    assert store.get_plan(v1["plan_id"])["topics"][0]["planned_seconds"] == 600
    assert [c["chat_session_id"] for c in store.list_plan_chats(result_id)] == [cid]            # the chat follows the editable plan
    tight = store.create_plan({**BODY, "hard_limit": True, "course_limit_seconds": 1200}, "x")
    cid2 = store.create_chat(tight["plan_id"])["chat_session_id"]
    chat2 = store.post_chat_message(cid2, "set topic 1 to 15 minutes")
    alt = store.decide_patch(cid2, chat2["patches"][0]["patch_id"], "ASK_FOR_ALTERNATIVE")
    assert alt["patches"][0]["status"] == "SUPERSEDED"
    assert [p["proposer"] for p in alt["patches"]] == ["DETERMINISTIC_PARSER", "DETERMINISTIC_ALTERNATIVE"]
    assert alt["patches"][1]["status"] == "PROPOSED" and alt["patches"][1]["plan_revision"] == 1
    assert "keeps the total within budget" in alt["messages"][-1]["content"] and alt["messages"][-1]["patch_id"] == alt["patches"][1]["patch_id"]
    applied = store.decide_patch(cid2, alt["patches"][1]["patch_id"], "APPLY")
    assert store.get_plan(tight["plan_id"])["topics"][1]["planned_seconds"] == 300 and applied["patches"][1]["status"] == "APPLIED"


def test_every_plan_item_validates_against_its_model(store):
    from mathbank_rest.stores.live import core

    plan = approved(store)
    chat = store.create_chat(plan["plan_id"])
    store.post_chat_message(chat["chat_session_id"], "set topic 1 to 5 minutes")
    for pk in (f"PLAN#{plan['plan_id']}", f"PLANKEY#{plan['plan_key']}", f"CHAT#{chat['chat_session_id']}"):
        parsed = core.parse(core.partition(pk, None))
        assert parsed and all(p.type in {"PLAN", "PLANKEY_COUNTER", "PLANKEY_EDITABLE", "CHAT", "MSG", "PATCH"} for p in parsed)
        for p in parsed:
            p.to_item()
