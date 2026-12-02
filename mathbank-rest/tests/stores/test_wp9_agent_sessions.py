"""WP9 agent-session store on moto (``mb-agent-sessions``): the ADK operations (create/get/list/append_event/delete with event
ordering, state merge, optimistic markers, S3 offload) and the link seam that mathbank-rest reads. ADK itself is not imported:
the agent's ``DynamoDBSessionService`` adapter is tested in ``mathbank-agent/tests``."""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from wp9_support import all_items, wp9_fixture  # noqa: F401  (fixture 'wp9')

from mathbank_rest import agent_transcripts as at
from mathbank_rest import stores
from mathbank_rest.stores import ddb
from mathbank_rest.stores.agent_sessions import (
    DynamoDBAgentSessionsStore,
    PostgresAgentSessionsStore,
)
from mathbank_rest.stores.agent_sessions.errors import (
    SessionAlreadyExists,
    SessionLinkedElsewhere,
    SessionNotFound,
    StaleSession,
)
from mathbank_rest.stores.errors import StoreNotImplemented, ValidationFailed

APP = "mathbank_tutor"
T0 = 1_780_000_000.25


@pytest.fixture()
def store(wp9):
    return DynamoDBAgentSessionsStore()


def new(store, user="u1", sid="s1", *, state=None, app_delta=None, user_delta=None, now=T0):
    return store.create_session(APP, user, sid, state=state or {}, app_delta=app_delta or {}, user_delta=user_delta or {}, now=now)


def event(n: int, text: str = "hi", *, author: str = "user", ts: float | None = None, eid: str | None = None) -> dict:
    return {"id": eid or str(uuid.uuid4()), "invocation_id": f"inv-{n}", "author": author, "timestamp": ts if ts is not None else T0 + n,
            "content": {"role": "user" if author == "user" else "model", "parts": [{"text": text}]}}


def append(store, session, ev, *, marker, delta=None, app_delta=None, user_delta=None, last=T0, last_id=None):
    return store.append_event(APP, "u1", "s1", event=ev, expected_marker=marker, last_update_time=last, last_event_id=last_id,
                              session_delta=delta or {}, app_delta=app_delta or {}, user_delta=user_delta or {})


# ------------------------------------------------------------------------------------------------ create

def test_create_writes_the_design_items_and_returns_the_merged_view(store):
    made = new(store, state={"topic": "geometry"}, app_delta={"theme": "dark"}, user_delta={"lang": "en"})
    assert made["marker"] == "v1" and made["state"] == {"topic": "geometry"}
    assert made["app_state"] == {"theme": "dark"} and made["user_state"] == {"lang": "en"}
    items = {i["type"]: i for i in all_items("agent_sessions")}
    session = items["SESSION"]
    assert session["PK"] == f"APP#{APP}#USER#u1" and session["SK"] == "SESSION#s1" and session["GSI1PK"] == f"APP#{APP}"
    assert session["GSI1SK"].startswith("UPD#") and session["GSI1SK"].endswith("#u1#s1") and session["GSI2PK"] == f"SID#{APP}#s1"
    assert session["state"] == {"topic": json.dumps("geometry")} and session["update_marker"] == "v1" and session["event_count"] == 0
    assert items["APP_STATE"]["PK"] == f"APP#{APP}" and items["APP_STATE"]["state"] == {"theme": '"dark"'}
    assert items["USER_STATE"]["PK"] == f"APP#{APP}#USER#u1" and items["USER_STATE"]["state"] == {"lang": '"en"'}


def test_a_second_session_merges_into_the_existing_app_and_user_state(store):
    new(store, "u1", "s1", app_delta={"a": 1}, user_delta={"x": 1})
    again = new(store, "u1", "s2", app_delta={"b": 2}, user_delta={"y": 2})
    assert again["app_state"] == {"a": 1, "b": 2} and again["user_state"] == {"x": 1, "y": 2}
    assert store.get_user_state(APP, "u1") == {"x": 1, "y": 2} and store.get_user_state(APP, "nobody") == {}


def test_creating_an_existing_session_is_already_exists(store):
    new(store)
    with pytest.raises(SessionAlreadyExists):
        new(store)
    assert len([i for i in all_items("agent_sessions") if i["type"] == "SESSION"]) == 1


def test_ids_with_a_hash_are_rejected(store):
    with pytest.raises(ValidationFailed):
        new(store, sid="a#b")


# ------------------------------------------------------------------------------------------------ append and read

def test_append_event_orders_by_timestamp_merges_state_and_advances_the_marker(store):
    new(store, state={"n": 0})
    first = append(store, None, event(1, "hello"), marker="v1", delta={"n": 1, "step": "a"}, app_delta={"turns": 1},
                   user_delta={"seen": True})
    assert first["marker"] == "v2" and first["update_time"] == T0 + 1
    second = append(store, None, event(3, "later", author=APP), marker="v2", delta={"n": 3}, last=T0 + 1)
    third = append(store, None, event(2, "between", ts=T0 + 2), marker="v3", last=T0 + 3)     # an older timestamp still appends
    assert (second["marker"], third["marker"]) == ("v3", "v4")
    got = store.get_session(APP, "u1", "s1")
    assert [e["content"]["parts"][0]["text"] for e in got["events"]] == ["hello", "between", "later"]     # timestamp order
    assert got["state"] == {"n": 3, "step": "a"} and got["app_state"] == {"turns": 1} and got["user_state"] == {"seen": True}
    assert got["marker"] == "v4" and got["update_time"] == T0 + 2      # the last write's event timestamp
    item = next(i for i in all_items("agent_sessions") if i["type"] == "SESSION")
    assert item["event_count"] == 3 and item["first_user_text"] == "hello" and item["version"] == 4


def test_events_with_equal_timestamps_keep_a_stable_order_by_id(store):
    new(store)
    ids = ["b" * 8 + "-0000-0000-0000-000000000001", "a" * 8 + "-0000-0000-0000-000000000002"]
    append(store, None, event(1, "x", ts=T0 + 1, eid=ids[0]), marker="v1")
    append(store, None, event(1, "y", ts=T0 + 1, eid=ids[1]), marker="v2", last=T0 + 1)
    assert [e["id"] for e in store.get_session(APP, "u1", "s1")["events"]] == sorted(ids)


def test_a_stale_marker_is_rejected_and_nothing_is_written(store):
    new(store)
    append(store, None, event(1), marker="v1")
    before = len(all_items("agent_sessions"))
    with pytest.raises(StaleSession):
        append(store, None, event(2), marker="v1", delta={"lost": 1}, app_delta={"lost": 1})
    assert len(all_items("agent_sessions")) == before
    got = store.get_session(APP, "u1", "s1")
    assert "lost" not in got["state"] and "lost" not in got["app_state"] and len(got["events"]) == 1


def test_two_writers_racing_from_the_same_marker_one_wins(store):
    new(store)
    one, two = event(1, "one"), event(2, "two")
    append(store, None, one, marker="v1")
    with pytest.raises(StaleSession):
        append(store, None, two, marker="v1")          # the loser read v1 before the winner committed
    assert [e["id"] for e in store.get_session(APP, "u1", "s1")["events"]] == [one["id"]]


def test_a_repeated_event_id_is_stale(store):
    new(store)
    ev = event(1)
    append(store, None, ev, marker="v1")
    with pytest.raises(StaleSession):
        append(store, None, ev, marker="v2", last=T0 + 1)


def test_a_missing_session_is_not_found(store):
    with pytest.raises(SessionNotFound):
        append(store, None, event(1), marker="v1")
    assert store.get_session(APP, "u1", "nope") is None


def test_a_marker_less_session_is_checked_against_the_stored_time_and_last_event(store):
    new(store)
    ev = event(1)
    append(store, None, ev, marker="v1")
    stale = store.append_event
    with pytest.raises(StaleSession):                  # older than storage and its last event is not the stored one
        stale(APP, "u1", "s1", event=event(2), expected_marker=None, last_update_time=T0, last_event_id=None, session_delta={},
              app_delta={}, user_delta={})
    ok = stale(APP, "u1", "s1", event=event(2, ts=T0 + 5), expected_marker=None, last_update_time=T0 + 1, last_event_id=ev["id"],
               session_delta={}, app_delta={}, user_delta={})
    assert ok["marker"] == "v3"


def test_get_session_filters_by_recent_count_and_timestamp(store):
    new(store)
    marker = "v1"
    for n in range(1, 6):
        marker = append(store, None, event(n, f"m{n}"), marker=marker, last=T0 + n - 1)["marker"]
    texts = lambda **kw: [e["content"]["parts"][0]["text"] for e in store.get_session(APP, "u1", "s1", **kw)["events"]]
    assert texts() == ["m1", "m2", "m3", "m4", "m5"]
    assert texts(num_recent_events=2) == ["m4", "m5"]                 # the newest two, oldest first
    assert texts(num_recent_events=0) == []
    assert texts(after_timestamp=T0 + 3) == ["m3", "m4", "m5"]
    assert texts(after_timestamp=T0 + 3, num_recent_events=1) == ["m5"]


def test_integral_timestamps_round_trip_through_dynamodb(store):
    """DynamoDB decodes 1e9 as an int; the models accept it."""
    new(store, now=1_780_000_000.0)
    append(store, None, event(1, ts=1_780_000_001.0), marker="v1", last=1_780_000_000.0)
    got = store.get_session(APP, "u1", "s1")
    assert got["create_time"] == 1_780_000_000.0 and got["events"][0]["timestamp"] == 1_780_000_001.0


def test_large_events_and_state_are_offloaded_to_s3_and_read_back(store):
    new(store)
    big = event(1, "x" * 30_000)
    marker = append(store, None, big, marker="v1")["marker"]
    raw = next(i for i in all_items("agent_sessions") if i["type"] == "EVENT")
    assert "event_json" not in raw and raw["event_json_ref"]["bytes"] > 30_000
    assert store.get_session(APP, "u1", "s1")["events"][0]["content"]["parts"][0]["text"] == "x" * 30_000
    assert marker == "v2"


# ------------------------------------------------------------------------------------------------ list and delete

def test_list_sessions_orders_by_update_time_and_merges_scopes(store):
    new(store, "u1", "old", user_delta={"k": 1}, app_delta={"a": 1}, now=T0)
    new(store, "u2", "new", now=T0 + 10)
    store.append_event(APP, "u1", "old", event=event(1, ts=T0 + 20), expected_marker="v1", last_update_time=T0, last_event_id=None,
                       session_delta={}, app_delta={}, user_delta={})
    mine = store.list_sessions(APP, "u1")
    assert [s["id"] for s in mine["sessions"]] == ["old"] and mine["user_states"] == {"u1": {"k": 1}} and mine["app_state"] == {"a": 1}
    everyone = store.list_sessions(APP)
    assert [(s["user_id"], s["id"]) for s in everyone["sessions"]] == [("u2", "new"), ("u1", "old")]     # oldest activity first
    assert everyone["user_states"]["u1"] == {"k": 1}
    assert store.list_sessions(APP, "nobody")["sessions"] == [] and store.list_sessions("other-app")["sessions"] == []


def test_delete_removes_the_session_its_events_and_offloaded_objects(store):
    new(store)
    append(store, None, event(1, "x" * 30_000), marker="v1")
    assert store.delete_session(APP, "u1", "s1") is None
    assert store.get_session(APP, "u1", "s1") is None
    assert {i["type"] for i in all_items("agent_sessions")} <= {"APP_STATE", "USER_STATE"}
    objects = ddb.client("s3").list_objects_v2(Bucket=ddb.data_bucket()).get("KeyCount", 0)
    assert objects == 0
    store.delete_session(APP, "u1", "s1")                       # a missing session is a no-op
    new(store)                                                  # the id can be reused with no leftover events
    assert store.get_session(APP, "u1", "s1")["events"] == []


# ------------------------------------------------------------------------------------------------ link seam

def test_facts_availability_owners_and_body_for_the_transcript_reads(store):
    assert store.get_availability() is False
    ddb.put_item("agent_sessions", {"PK": "META#SCHEMA", "SK": "META", "type": "META", "schema": "dynamodb-v1", "adk_version": "2.11.0",
                                    "pg_schema_version": "1"})
    assert store.get_availability() is True
    new(store, "u1", "s1")
    new(store, "u2", "s1")                                     # the same id under another user (admin ambiguity case)
    marker = append(store, None, event(1, "What is a prime?"), marker="v1")["marker"]
    append(store, None, event(2, "A number...", author=APP), marker=marker, last=T0 + 1)
    assert store.exists_session(APP, "u1", "s1") and not store.exists_session(APP, "u1", "zz")
    facts = store.get_session_facts([(APP, "u1", "s1"), (APP, "u1", "missing")])
    assert set(facts) == {(APP, "u1", "s1")}
    fact = facts[(APP, "u1", "s1")]
    assert fact["event_count"] == 2 and fact["first_message"] == "What is a prime?"
    assert fact["session_updated_at"] == dt.datetime.fromtimestamp(T0 + 2, dt.UTC)
    assert sorted(store.list_session_owners(APP, "s1")) == ["u1", "u2"] and store.list_session_owners(APP, "none") == []
    session, events = store.read_session_body(APP, "u1", "s1")
    assert session["update_time"] == dt.datetime.fromtimestamp(T0 + 2, dt.UTC)
    assert [e["event_data"]["author"] for e in events] == ["user", APP]
    assert at.build_transcript(events, include_tools=False)[0]["text"] == "What is a prime?"
    assert store.read_session_body(APP, "u1", "missing") == (None, [])


def test_unlinked_count_excludes_linked_sessions(store):
    for sid in ("a", "b", "c"):
        new(store, "u1", sid)
    new(store, "u2", "d")
    assert store.count_unlinked(set()) == 4
    assert store.count_unlinked({(APP, "u1", "a"), (APP, "u2", "d"), (APP, "u9", "ghost")}) == 2     # a ghost link is not subtracted


def test_link_op_marks_the_session_without_touching_the_marker(store):
    new(store)
    student, other = str(uuid.uuid4()), str(uuid.uuid4())
    ddb.transact([store.link_session_op(APP, "u1", "s1", student)])
    ddb.transact([store.link_session_op(APP, "u1", "s1", student)])                  # idempotent for the same student
    item = next(i for i in all_items("agent_sessions") if i["type"] == "SESSION")
    assert item["linked_student_id"] == student and item["linked_at"] and item["update_marker"] == "v1"
    with pytest.raises(SessionLinkedElsewhere):
        ddb.transact([store.link_session_op(APP, "u1", "s1", other)])
    with pytest.raises(SessionLinkedElsewhere):                                       # a vanished session cannot be linked
        ddb.transact([store.link_session_op(APP, "u1", "gone", student)])
    append(store, None, event(1), marker="v1")                                       # ADK keeps appending after a link


def test_migrated_items_are_served(store):
    """Items shaped like ``mathbank-db/aws/dynamo/specs/staff.py`` output (state as JSON strings, EVT sort key in µs)."""
    sid, eid = "legacy-session", str(uuid.uuid4())
    ts = 1_760_000_000.123456
    ddb.put_item("agent_sessions", {
        "PK": f"APP#{APP}#USER#anonymous", "SK": f"SESSION#{sid}", "type": "SESSION", "GSI1PK": f"APP#{APP}",
        "GSI1SK": f"UPD#2025-10-09T08:53:20.123456Z#anonymous#{sid}", "GSI2PK": f"SID#{APP}#{sid}", "GSI2SK": "USER#anonymous",
        "app_name": APP, "user_id": "anonymous", "session_id": sid, "state": {"k": '"v"'}, "create_time": ts, "update_time": ts,
        "update_marker": "v1", "version": 1, "event_count": 1, "first_user_text": "hi"})
    data = {"author": "user", "content": {"parts": [{"text": "hi"}]}, "invocation_id": "inv"}
    ddb.put_item("agent_sessions", {"PK": f"SESS#{APP}#anonymous#{sid}", "SK": f"EVT#{round(ts * 1e6):017d}#{eid}", "type": "EVENT",
                                    "app_name": APP, "user_id": "anonymous", "session_id": sid, "event_id": eid, "invocation_id": "inv",
                                    "timestamp": ts, "author": "user", "partial": False, "event_json": json.dumps(data, sort_keys=True)})
    got = store.get_session(APP, "anonymous", sid)
    assert got["state"] == {"k": "v"} and got["events"][0]["id"] == eid and got["events"][0]["timestamp"] == ts
    appended = store.append_event(APP, "anonymous", sid, event=event(1, ts=ts + 1), expected_marker="v1", last_update_time=ts,
                                  last_event_id=eid, session_delta={}, app_delta={}, user_delta={})
    assert appended["marker"] == "v2" and len(store.get_session(APP, "anonymous", sid)["events"]) == 2


# ------------------------------------------------------------------------------------------------ registry and seams

def test_the_postgres_store_serves_the_link_seam_only():
    for call in (lambda s: s.create_session(), lambda s: s.get_session(), lambda s: s.append_event(), lambda s: s.delete_session(),
                 lambda s: s.list_sessions(), lambda s: s.get_user_state()):
        with pytest.raises(StoreNotImplemented):
            call(PostgresAgentSessionsStore())
    assert stores.IMPLEMENTATIONS["agent_sessions"].keys() == {"postgres", "dynamodb"}


def test_adk_sessions_seam_follows_the_flag(store, monkeypatch):
    from mathbank_rest.config import settings

    ddb.put_item("agent_sessions", {"PK": "META#SCHEMA", "SK": "META", "type": "META", "schema": "dynamodb-v1", "adk_version": "2.11.0",
                                    "pg_schema_version": "1"})
    monkeypatch.setattr(settings, "agent_sessions_store", "dynamodb")
    new(store, "u1", "s1")
    assert at.adk_sessions.available() and at.adk_sessions.session_exists(APP, "u1", "s1")
    assert at.adk_sessions.owners(APP, "s1") == ["u1"] and at.adk_sessions.unlinked_count(set()) == 1
    assert at.adk_sessions.body(APP, "u1", "s1")[0]["create_time"] == dt.datetime.fromtimestamp(T0, dt.UTC)


def test_frozen_sessions_serve_reads_and_reject_writes(store):
    from mathbank_rest.stores.errors import StoreFrozen

    new(store)
    frozen = stores.FrozenProxy("agent_sessions", store)
    assert frozen.get_session(APP, "u1", "s1")["id"] == "s1"
    with pytest.raises(StoreFrozen):
        frozen.create_session(APP, "u1", "s2", state={}, app_delta={}, user_delta={}, now=T0)
