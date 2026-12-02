"""WP7: activity runs on mb-live (moto): inline definitions as ACTDEF with server-chosen provenance, server-side grading from the
ACT answer-key snapshot, no answer-key leakage before the reveal, the OPEN -> CLOSED -> REVEALED state machine, response history,
and the published-bank path through the content store (ACT-F03, F04, F05, F06, F09, F10, S06)."""
from __future__ import annotations

import json
import uuid

import pytest
from test_wp4_learning import ACT1, ACT2, KEY_SENTINELS, seed_keys
from wp7_support import cmd, items, join, live_table, poll, started, store  # noqa: F401

from mathbank_rest import activity_scoring as scoring
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.stores import ddb

LEAKS = ("correct_option", "correctness_policy", "answer_key", "is_correct", "correct_rate")


def open_poll(store, sid, **kw):
    out = cmd(store, sid, "OPEN_ACTIVITY", payload={"definition": poll(**kw.pop("definition", {})), **kw})
    assert out["status"] == "ACCEPTED", out
    return out["event"]["payload"]["activity_instance_id"]


def answer(store, sid, pid, aid, option, ccid=None, **extra):
    return store.execute_command(sid, "RESPONSE_SUBMIT", "STUDENT", pid, ccid or str(uuid.uuid4()), None,
                                 {"activity_instance_id": aid, "option": option, **extra})


def student_view(store, sid, pid) -> str:
    """Everything a student can read about the session, as one string."""
    return json.dumps([store.get_snapshot(sid, "STUDENT", pid), store.list_events(sid, 0, 1000, "STUDENT", pid)], default=str)


def test_inline_definitions_are_actdef_items_with_server_chosen_provenance(store):
    out = store.create_activity_definition({"prompt": "Q?", "options": poll()["options"], "activity_type": "LIVE_POLL",
                                            "source_type": "INSTRUCTOR_CREATED", "correctness_policy": {"correct_option": "A"}}, "instructor:alice")
    raw = ddb.get_item("live", f"ACTDEF#{out['activity_id']}", "META")
    assert raw["type"] == "ACTDEF" and raw["source_type"] == "INSTRUCTOR_CREATED" and raw["persistence_mode"] == "SESSION"
    assert raw["ttl"] > 0 and out["correctness_policy"] == {"correct_option": "A"}
    ai = store.create_activity_definition({"prompt": "Q?", "options": poll()["options"], "activity_type": "LIVE_POLL"}, "agent:mathbank_tutor")
    assert ddb.get_item("live", f"ACTDEF#{ai['activity_id']}", "META")["source_type"] == "LIVE_AGENT_CREATED"
    for body in ({"persistence_mode": "STATIC"}, {"source_type": "PRECOMPILED"}, {"source_type": "CORPUS_DERIVED"}):
        with pytest.raises(LiveError) as e:
            store.create_activity_definition({"prompt": "Q?", "options": poll()["options"], **body}, "instructor:alice")
        assert (e.value.status_code, e.value.code) == (422, "ACTIVITY_INVALID") and "admin/activities" in str(e.value)
    with pytest.raises(LiveError):
        store.create_activity_definition({"prompt": "Q?", "options": [{"key": "A"}], "activity_type": "MCQ"}, "instructor:alice")
    with pytest.raises(LiveError):
        store.create_activity_definition({"prompt": "Q?", "activity_type": "POLL"}, "instructor:alice")
    with pytest.raises(LiveError) as e:
        store.create_activity_definition({"prompt": "Q?", "options": [{"key": "A", "label": "<script>x</script>"}, {"key": "B"}]}, "instructor:alice")
    assert e.value.code == "ACTIVITY_INVALID"


def test_a_session_activity_can_be_opened_by_its_definition_id(store, content_table, monkeypatch):
    from mathbank_rest.config import settings

    monkeypatch.setattr(settings, "content_store", "dynamodb")
    sid = started(store)
    made = store.create_activity_definition(poll(), "instructor:alice")
    aid = cmd(store, sid, "OPEN_ACTIVITY", payload={"activity_id": made["activity_id"]})["event"]["payload"]["activity_instance_id"]
    assert ddb.get_item("live", f"SESSION#{sid}", f"ACT#{aid}")["activity_id"] == made["activity_id"]
    assert cmd(store, sid, "OPEN_ACTIVITY", payload={"activity_id": str(uuid.uuid4())})["error"]["code"] == "ACTIVITY_DEFINITION_NOT_FOUND"


def test_responses_are_graded_server_side_and_no_answer_key_reaches_a_student(store):
    sid = started(store)
    ada, a = join(store, sid)
    bea, b = join(store, sid)
    cai, c = join(store, sid)
    aid = open_poll(store, sid)
    act = ddb.get_item("live", f"SESSION#{sid}", f"ACT#{aid}")
    assert act["answer_key"] == {"correct_option": "B"} and "correct_option" not in json.dumps(act["public"])
    meta = items(sid, "META")[0]
    assert meta["open_activity_instance_id"] == aid and "correct_option" not in json.dumps(meta["stage_activity"])
    assert answer(store, sid, a, aid, "B", confidence=4)["status"] == "ACCEPTED"
    assert answer(store, sid, b, aid, "B")["status"] == "ACCEPTED"
    assert answer(store, sid, c, aid, "A")["status"] == "ACCEPTED"
    by_pid = {r["participant_id"]: r for r in items(sid, f"ACT#{aid}#RESP#")}
    assert [by_pid[p]["is_correct"] for p in (a, b, c)] == [True, True, False]
    assert by_pid[a]["GSI1PK"] == f"STUDENT#{ada}" and by_pid[a]["GSI1SK"].startswith("LIVERESP#")
    seen = student_view(store, sid, a)
    for secret in LEAKS:
        assert secret not in seen, secret
    accepted = [e for e in store.list_events(sid, 0, 100, "STUDENT", a)["events"] if e["event_type"] == "activity.response.accepted"]
    assert accepted and accepted[0]["payload"] == {"activity_instance_id": aid, "accepted": True}
    staff_events = store.list_events(sid, 0, 100)["events"]
    agg_event = [e for e in staff_events if e["event_type"] == "activity.aggregate.updated"][-1]
    assert agg_event["audience"] == "INSTRUCTOR" and agg_event["payload"]["response_count"] == 3
    agg = store.get_activity_aggregate(sid, aid)
    assert agg["option_counts"] == {"A": 1, "B": 2, "C": 0} and agg["correct_rate"] == 0.667 and agg["recommended_branch"] == "REINFORCE"
    assert agg["average_confidence"] == 4 and agg["correct_option"] == "B"


def test_close_recommends_a_branch_and_reveal_is_terminal(store):
    sid = started(store)
    _, a = join(store, sid)
    aid = open_poll(store, sid)
    answer(store, sid, a, aid, "B")
    closed = cmd(store, sid, "CLOSE_ACTIVITY", payload={"activity_instance_id": aid})
    assert closed["event"]["payload"]["status"] == "CLOSED"
    recs = store.list_recommendations(sid, "PROPOSED")
    assert [r["source"] for r in recs] == ["POLL_BRANCH"] and recs[0]["action"]["payload"]["branch"] == "CONTINUE"
    assert answer(store, sid, a, aid, "A")["error"]["code"] == "ACTIVITY_CLOSED"
    assert cmd(store, sid, "CLOSE_ACTIVITY", payload={"activity_instance_id": aid})["error"]["code"] == "ACTIVITY_CLOSED"
    revealed = cmd(store, sid, "REVEAL_ACTIVITY", payload={"activity_instance_id": aid})
    payload = revealed["event"]["payload"]
    assert payload["aggregate"]["correct_option"] == "B" and payload["widget_instance_id"] == f"poll-{aid[:8]}"
    assert cmd(store, sid, "CLOSE_ACTIVITY", payload={"activity_instance_id": aid})["error"]["code"] == "ACTIVITY_REVEALED"
    assert cmd(store, sid, "REVEAL_ACTIVITY", payload={"activity_instance_id": aid})["error"]["code"] == "ACTIVITY_REVEALED"
    stage = store.get_snapshot(sid, "STUDENT", a)
    assert stage["activity"]["status"] == "REVEALED" and stage["activity_aggregate"]["correct_option"] == "B"
    assert [w["widget_instance_id"] for w in stage["widgets"]] == [f"poll-{aid[:8]}"]
    assert items(sid, "META")[0].get("open_activity_instance_id") is None


def test_one_open_activity_per_session_and_the_previous_is_closed(store):
    sid = started(store)
    first = open_poll(store, sid)
    second = open_poll(store, sid, definition={"prompt": "Next?"})
    status = {r["activity_instance_id"]: r["status"] for r in items(sid, "ACT#") if r["type"] == "ACT"}
    assert status == {first: "CLOSED", second: "OPEN"}
    assert items(sid, "META")[0]["open_activity_instance_id"] == second
    runs = store.list_session_activities(sid)
    assert [r["status"] for r in runs] == ["OPEN", "CLOSED"] and runs[0]["activity_instance_id"] == second


def test_closes_at_is_enforced_and_a_changed_answer_keeps_its_history(store):
    sid = started(store)
    st, a = join(store, sid)
    aid = open_poll(store, sid, seconds=60)
    first = answer(store, sid, a, aid, "A")
    second = answer(store, sid, a, aid, "B")
    assert first["status"] == second["status"] == "ACCEPTED"
    live = ddb.get_item("live", f"SESSION#{sid}", f"ACT#{aid}#RESP#{a}")
    assert live["attempt_no"] == 2 and live["response"] == {"option": "B"} and live["is_correct"] is True
    hist = items(sid, f"ACT#{aid}#RHIST#")
    assert len(hist) == 1 and hist[0]["SK"].endswith(f"#{a}#0001") and hist[0]["response"] == {"option": "A"}
    assert store.get_activity_aggregate(sid, aid)["option_counts"] == {"A": 0, "B": 1, "C": 0}
    ddb.client().update_item(TableName="mb-live-ut", Key={"PK": {"S": f"SESSION#{sid}"}, "SK": {"S": f"ACT#{aid}"}},
                             UpdateExpression="SET closes_at = :t", ExpressionAttributeValues={":t": {"S": "2020-01-01T00:00:00.000000Z"}})
    late = answer(store, sid, a, aid, "C")
    assert late["status"] == "REJECTED" and late["error"]["code"] == "ACTIVITY_CLOSED"
    mine = store.list_learner_live_activities(st)
    assert len(mine) == 1 and mine[0]["is_correct"] is None and mine[0]["response"] == {"option": "B"}   # not revealed yet
    assert store.list_learner_live_sessions(st)[0]["session_id"] == sid


def test_the_aggregate_belongs_to_its_session_and_raw_responses_honour_anonymity(store):
    sid = started(store)
    other = started(store, title="Other")
    _, a = join(store, sid)
    aid = open_poll(store, sid, anonymous=True)
    answer(store, sid, a, aid, "B", confidence=2)
    with pytest.raises(LiveError) as e:
        store.get_activity_aggregate(other, aid)
    assert (e.value.status_code, e.value.code) == (404, "ACTIVITY_NOT_FOUND")
    with pytest.raises(LiveError):
        store.list_activity_responses(other, aid)
    anon = store.list_activity_responses(sid, aid)
    assert anon[0]["participant_id"] == "anonymous-1" and anon[0]["response"] == {"option": "B"} and anon[0]["is_correct"] is True
    named = open_poll(store, sid, anonymous=False)
    answer(store, sid, a, named, "A")
    assert store.list_activity_responses(sid, named)[0]["participant_id"] == a


def test_the_published_bank_is_graded_from_its_key_through_the_content_store(content_table, live_table, monkeypatch):
    from mathbank_rest import stores
    from mathbank_rest.config import settings

    monkeypatch.setattr(settings, "content_store", "dynamodb")
    seed_keys()
    store = stores.get_store("live")
    sid = started(store)
    _, a = join(store, sid)
    _, b = join(store, sid)
    aid = cmd(store, sid, "OPEN_ACTIVITY", payload={"activity_id": ACT1})["event"]["payload"]["activity_instance_id"]
    act = ddb.get_item("live", f"SESSION#{sid}", f"ACT#{aid}")
    assert act["definition_source"] == "CONTENT" and act["public"]["options"] == ["x = 1", "x = 2"]
    assert answer(store, sid, a, aid, "x = 1")["status"] == "ACCEPTED"
    assert answer(store, sid, b, aid, "x = 2")["status"] == "ACCEPTED"
    graded = {r["participant_id"]: r["is_correct"] for r in items(sid, f"ACT#{aid}#RESP#")}
    assert graded == {a: True, b: False}
    for sentinel in KEY_SENTINELS:
        assert sentinel not in student_view(store, sid, a)
    numeric = cmd(store, sid, "OPEN_ACTIVITY", payload={"activity_id": ACT2})["event"]["payload"]["activity_instance_id"]
    assert answer(store, sid, a, numeric, None, text="4")["status"] == "ACCEPTED"
    assert items(sid, f"ACT#{numeric}#RESP#")[0]["is_correct"] is True


@pytest.mark.parametrize(("options", "policy", "payload", "expected"), [
    ([{"key": "A"}, {"key": "B"}], {"correct_option": "B"}, {"option": "B"}, True),
    ([{"key": "A"}, {"key": "B"}], {"correct_option": "B"}, {"option": "A"}, False),
    (["x", "y"], {"correct_index": 1}, {"option": "y"}, True),
    (["x", "y", "z"], {"correct_indices": [0, 2]}, {"option": ["z", "x"]}, True),
    (["x", "y", "z"], {"correct_indices": [0, 2]}, {"option": ["x"]}, False),
    ([], {"numeric_answer": 2.5}, {"text": "2.5"}, True),
    ([], {"correct_value": 4, "tolerance": 0.1}, {"text": "4.05"}, True),
    ([], {"correct_value": 4}, {"text": "four"}, False),
    ([{"key": "A"}], {}, {"option": "A"}, None),
])
def test_both_correctness_vocabularies_grade_the_same_way(options, policy, payload, expected):
    assert scoring.grade_live_response(options, policy, payload) is expected


def test_live_correct_option_names_only_a_single_key():
    assert scoring.live_correct_option(["x", "y"], {"correct_index": 1}) == "y"
    assert scoring.live_correct_option(["x", "y"], {"correct_indices": [0, 1]}) is None
