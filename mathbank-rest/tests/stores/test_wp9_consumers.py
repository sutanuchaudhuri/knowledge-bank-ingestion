"""WP9 stream consumers: the session purge (events and offloaded objects) and the immutability / tamper alarms."""
from __future__ import annotations

import uuid

import pytest
from wp9_support import all_items, wp9_fixture  # noqa: F401  (fixture 'wp9')

from mathbank_rest import learner_consumers, staff_consumers
from mathbank_rest.stores import ddb
from mathbank_rest.stores.agent_sessions import DynamoDBAgentSessionsStore

APP = "mathbank_tutor"
TTL = {"principalId": "dynamodb.amazonaws.com", "type": "Service"}


def record(name: str, old: dict | None = None, new: dict | None = None, *, ttl: bool = False, seq: str | None = None) -> dict:
    image = old or new or {}
    return {"eventID": uuid.uuid4().hex, "eventName": name, **({"userIdentity": TTL} if ttl else {}),
            "dynamodb": {"Keys": {"PK": image.get("PK", "x"), "SK": image.get("SK", "y")}, "OldImage": old, "NewImage": new,
                         "SequenceNumber": seq or uuid.uuid4().hex}}


def test_removing_a_session_purges_its_events_and_objects(wp9):
    store = DynamoDBAgentSessionsStore()
    store.create_session(APP, "u1", "s1", state={}, app_delta={}, user_delta={}, now=1.5)
    for i in range(3):
        store.append_event(APP, "u1", "s1", event={"id": str(uuid.uuid4()), "invocation_id": "i", "author": "user", "timestamp": 2.5 + i,
                                                   "content": {"parts": [{"text": "x" * (30_000 if i == 0 else 5)}]}},
                           expected_marker=f"v{i + 1}", last_update_time=1.5, last_event_id=None, session_delta={}, app_delta={},
                           user_delta={})
    session = next(i for i in all_items("agent_sessions") if i["type"] == "SESSION")
    # the SESSION item was removed by something other than delete_session (TTL, erasure): events are still there
    ddb.client().delete_item(TableName=ddb.table_name("agent_sessions"), Key={"PK": {"S": session["PK"]}, "SK": {"S": session["SK"]}})
    assert len([i for i in all_items("agent_sessions") if i["type"] == "EVENT"]) == 3
    out = staff_consumers.sessions_purge_handler({"Records": [record("REMOVE", old=session), record("INSERT", new=session)],
                                                 }, store=store)
    assert out == {"batchItemFailures": []}
    assert {i["type"] for i in all_items("agent_sessions")} <= {"APP_STATE", "USER_STATE"}
    assert ddb.client("s3").list_objects_v2(Bucket=ddb.data_bucket()).get("KeyCount", 0) == 0


def test_a_failing_purge_is_reported_with_the_later_records_of_the_same_item():
    class Boom:
        def purge_events(self, *a):
            raise RuntimeError("throttled")

    session = {"PK": f"APP#{APP}#USER#u1", "SK": "SESSION#s1", "type": "SESSION", "app_name": APP, "user_id": "u1", "session_id": "s1"}
    out = staff_consumers.sessions_purge_handler({"Records": [record("REMOVE", old=session, seq="1"), record("REMOVE", old=session, seq="2")]},
                                                 store=Boom())
    assert out["batchItemFailures"] == [{"itemIdentifier": "1"}, {"itemIdentifier": "2"}]


@pytest.mark.parametrize("kind", sorted(staff_consumers.SOCRATIC_IMMUTABLE))
def test_changing_an_immutable_socratic_item_raises_an_alarm(kind):
    before = learner_consumers.COUNTERS[staff_consumers.SOCRATIC_METRIC]
    old = {"PK": "STRATEGY#S", "SK": "STRATEGY", "type": kind}
    out = staff_consumers.socratic_integrity_handler({"Records": [record("MODIFY", old=old, new={**old, "label": "changed"}),
                                                                 record("REMOVE", old=old), record("REMOVE", old=old, ttl=True),
                                                                 record("INSERT", new=old)]})
    assert len(out["violations"]) == 2 and out["batchItemFailures"] == []
    assert learner_consumers.COUNTERS[staff_consumers.SOCRATIC_METRIC] == before + 2


def test_mutable_socratic_items_may_change():
    old = {"PK": "WF#1", "SK": "WF", "type": "WORKFLOW"}
    assert staff_consumers.socratic_integrity_handler({"Records": [record("MODIFY", old=old, new={**old, "title": "x"})]})["violations"] == []


def test_any_audit_change_except_ttl_is_tamper():
    old = {"PK": "ENTITY#X#1", "SK": "AT#00000000000000001#a", "type": "AUDIT"}
    before = learner_consumers.COUNTERS[staff_consumers.AUDIT_METRIC]
    out = staff_consumers.audit_tamper_handler({"Records": [record("INSERT", new=old), record("MODIFY", old=old, new={**old, "action": "X"}),
                                                           record("REMOVE", old=old), record("REMOVE", old=old, ttl=True)]})
    assert len(out["violations"]) == 2 and learner_consumers.COUNTERS[staff_consumers.AUDIT_METRIC] == before + 2
