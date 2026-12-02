"""WP7: recommendations, takeover / release, groups and the tutor context on mb-live (moto) (design C3 §4.2 TAKEOVER, §4.5; LIV-F02,
LIV-F04, LIV-F08, LIV-F10, LIV-S02, LIV-S05)."""
from __future__ import annotations

import json
import uuid

import pytest
from wp7_support import ALICE, cmd, items, join, live_table, started, store  # noqa: F401

from mathbank_rest.live_runtime import LiveError
from mathbank_rest.stores import ddb


def recs(sid):
    return {r["recommendation_id"]: r for r in items(sid, "REC#")}


def propose(store, sid, action, version=None, **kw):
    version = version if version is not None else store.get_snapshot(sid)["state_version"]
    return store.propose_ai_action(sid, action, "because", version, **kw)


def test_a_stale_proposal_is_recorded_as_stale_and_emits_nothing(store):
    sid = started(store)
    last = store.get_realtime_head(sid)["last_sequence"]
    out = propose(store, sid, {"command_type": "NEXT"}, version=1)
    assert out["status"] == "STALE" and out["applied"] is False
    rec = recs(sid)[out["recommendation_id"]]
    assert rec["status"] == "STALE" and rec["decided_by"] == "system" and "decided_at" in rec
    assert store.get_realtime_head(sid)["last_sequence"] == last


def test_the_ai_auto_applies_allow_listed_actions_in_the_same_transaction_as_the_recommendation(store):
    sid = started(store)
    out = propose(store, sid, {"command_type": "NEXT"})
    assert out["status"] == "ACCEPTED" and out["applied"] is True and out["result"]["event"]["payload"]["reason"] == "next"
    rec = recs(sid)[out["recommendation_id"]]
    assert rec["status"] == "ACCEPTED" and rec["decided_by"] == "policy:auto"
    assert any(i["SK"] == f"CMD#auto:ai_tutor#rec:{out['recommendation_id']}" for i in items(sid, "CMD#"))
    rejected = propose(store, sid, {"command_type": "NEXT"})                       # already on the last topic
    assert rejected["status"] == "REJECTED" and rejected["applied"] is False
    assert recs(sid)[rejected["recommendation_id"]]["status"] == "REJECTED"
    assert store.get_snapshot(sid)["current_topic_index"] == 1


def test_non_allow_listed_or_unsafe_proposals_queue_or_fail(store):
    sid = started(store)
    queued = propose(store, sid, {"command_type": "LOCK_AGENT"})
    assert queued["status"] == "PROPOSED"
    assert [e["event_type"] for e in store.list_events(sid, 0, 100)["events"]][-1] == "recommendation.proposed"
    assert "recommendation.proposed" not in json.dumps(store.list_events(sid, 0, 100, "STUDENT", join(store, sid)[1])["events"])
    with pytest.raises(LiveError) as e:
        propose(store, sid, {"command_type": "NOPE"})
    assert e.value.code == "UNKNOWN_ACTION"
    hard = store.create_session({"title": "h", "hard_limit": True, "course_limit_seconds": 600}, ALICE)["session_id"]
    with pytest.raises(LiveError) as e:
        propose(store, hard, {"command_type": "EXTEND", "payload": {"seconds": 60}})
    assert (e.value.status_code, e.value.code) == (409, "HARD_LIMIT")
    cmd(store, sid, "TAKEOVER")                                                    # an instructor in control: the AI only proposes
    assert propose(store, sid, {"command_type": "NEXT"})["status"] == "PROPOSED"


def test_a_rejected_accept_keeps_the_recommendation_retryable(store):
    sid = started(store)
    cmd(store, sid, "PAUSE")
    rid = propose(store, sid, {"command_type": "LOCK_AGENT"})["recommendation_id"]
    rid2 = store.instructor_nl(sid, "pause", ALICE)["actions"][0]["recommendation_id"]       # PAUSE while already paused
    out = store.decide_recommendation(sid, rid2, "ACCEPT", ALICE, None)
    assert out["status"] == "PROPOSED" and out["result"]["error"]["code"] == "ALREADY_PAUSED"
    rec = recs(sid)[rid2]
    assert rec["status"] == "PROPOSED" and rec["attempt_count"] == 1 and rec["last_error"] == "ALREADY_PAUSED" and "decided_at" not in rec
    cmd(store, sid, "RESUME")
    ok = store.decide_recommendation(sid, rid2, "ACCEPT", ALICE, None)                       # new attempt, new command id
    assert ok["status"] == "ACCEPTED" and store.get_snapshot(sid)["status"] == "PAUSED"
    assert recs(sid)[rid2]["decided_by"] == ALICE
    cmds = sorted(i["SK"] for i in items(sid, f"CMD#{ALICE}#rec:{rid2}"))
    assert cmds == [f"CMD#{ALICE}#rec:{rid2}:1", f"CMD#{ALICE}#rec:{rid2}:2"]
    with pytest.raises(LiveError) as e:
        store.decide_recommendation(sid, rid2, "ACCEPT", ALICE, None)
    assert (e.value.status_code, e.value.code) == (409, "RECOMMENDATION_DECIDED")
    assert store.decide_recommendation(sid, rid, "REJECT", ALICE, None) == {"recommendation_id": rid, "status": "REJECTED"}
    with pytest.raises(LiveError) as e:
        store.decide_recommendation(sid, str(uuid.uuid4()), "ACCEPT", ALICE, None)
    assert e.value.status_code == 404
    for r in recs(sid).values():                                                              # PROPOSED <=> not decided
        assert (r["status"] == "PROPOSED") == ("decided_at" not in r)


def test_accepting_a_recommendation_whose_command_stales_recommendations_is_one_clean_transaction(store):
    """LOCK_AGENT stales every proposed AI recommendation, including the one being accepted: the acceptance wins."""
    sid = started(store)
    rid = propose(store, sid, {"command_type": "LOCK_AGENT"})["recommendation_id"]
    other = propose(store, sid, {"command_type": "UNLOCK_AGENT"})["recommendation_id"]
    out = store.decide_recommendation(sid, rid, "ACCEPT", ALICE, None)
    assert out["status"] == "ACCEPTED" and store.get_snapshot(sid)["agent_locked"] is True
    assert recs(sid)[rid]["status"] == "ACCEPTED" and recs(sid)[rid]["decided_by"] == ALICE
    assert recs(sid)[other]["status"] == "STALE" and recs(sid)[other]["decided_by"] == "lock"


def test_a_stale_version_stales_the_recommendation(store):
    sid = started(store)
    rid = store.instructor_nl(sid, "next", ALICE)["actions"][0]["recommendation_id"]
    out = store.decide_recommendation(sid, rid, "ACCEPT", ALICE, 99)
    assert out["status"] == "STALE" and out["result"]["error"]["code"] == "STALE_VERSION"
    assert recs(sid)[rid]["status"] == "STALE" and "decided_at" in recs(sid)[rid]


def test_instructor_natural_language_proposes_and_optionally_applies(store):
    sid = started(store)
    assert store.instructor_nl(sid, "gibberish xyzzy", ALICE)["understood"] is False
    proposed = store.instructor_nl(sid, "next", ALICE)
    assert proposed["actions"][0]["status"] == "PROPOSED" and store.get_snapshot(sid)["current_topic_index"] == 0
    applied = store.instructor_nl(sid, "lock the agent", ALICE, auto_apply=True)
    assert applied["actions"][0]["status"] == "ACCEPTED" and store.get_snapshot(sid)["agent_locked"] is True
    assert store.list_recommendations(sid, "PROPOSED")[0]["source"] == "INSTRUCTOR_NL"
    assert store.get_snapshot(sid)["recommendations"][0]["status"] == "PROPOSED"


def test_session_takeover_release_and_the_private_handoff_packet(store):
    sid = started(store)
    _, a = join(store, sid)
    store.execute_command(sid, "HINT_REQUEST", "STUDENT", a, "h1", None, {"text": "stuck"})
    store.execute_command(sid, "QUESTION_ASK", "STUDENT", a, "q1", None, {"text": "why?"})
    pending = propose(store, sid, {"command_type": "LOCK_AGENT"})["recommendation_id"]
    took = cmd(store, sid, "TAKEOVER")
    assert took["status"] == "ACCEPTED" and took["handoff_packet"]["scope"] == "SESSION"
    assert took["handoff_packet"]["hints_used"] == 1 and took["event"]["payload"]["stale_recommendations"] == 1
    assert recs(sid)[pending]["status"] == "STALE" and recs(sid)[pending]["decided_by"] == "takeover"
    snap = store.get_snapshot(sid)
    assert snap["control_mode"] == "INSTRUCTOR_ACTIVE" and snap["takeovers"][0]["scope"] == "SESSION"
    assert ddb.get_item("live", f"SESSION#{sid}", "TAKEOVER_ACTIVE#SESSION#*")["takeover_id"] == snap["takeovers"][0]["takeover_id"]
    assert cmd(store, sid, "TAKEOVER")["error"]["code"] == "ALREADY_TAKEN_OVER"
    student_events = json.dumps(store.list_events(sid, 0, 500, "STUDENT", a)["events"])
    assert "handoff" not in student_events and "stuck" not in student_events
    staff_packets = [e for e in store.list_events(sid, 0, 500)["events"] if e["event_type"] == "instructor.handoff_packet"]
    assert staff_packets and staff_packets[0]["audience"] == "INSTRUCTOR"
    ai = store.execute_command(sid, "TUTOR_MESSAGE", "AI_TUTOR", "agent:mathbank_tutor", "t1", snap["state_version"], {"text": "hi"})
    assert ai["error"]["code"] == "AI_NOT_IN_CONTROL"
    assert store.get_tutor_context(sid, a)["ai_in_control"] is False
    released = cmd(store, sid, "RELEASE")
    assert released["status"] == "ACCEPTED" and ddb.get_item("live", f"SESSION#{sid}", "TAKEOVER_ACTIVE#SESSION#*") is None
    history = store.list_takeovers(sid)
    assert len(history) == 1 and history[0]["ended_at"] is not None
    assert store.get_snapshot(sid)["control_mode"] == "AI_ACTIVE" and "controller" not in items(sid, "META")[0]
    assert cmd(store, sid, "RELEASE")["error"]["code"] == "NO_ACTIVE_TAKEOVER"
    assert store.get_tutor_context(sid, a)["ai_in_control"] is True
    assert store.get_handoff_packet(sid, "SESSION", "*")["scope"] == "SESSION"
    assert store.get_handoff_packet(sid, "STUDENT", a)["hints_used"] == 1


def test_student_and_group_takeovers_with_real_groups(store):
    sid = started(store)
    (_, a), (_, b), (_, c) = (join(store, sid) for _ in range(3))
    assert cmd(store, sid, "SET_PARTICIPANT_GROUP", payload={"participant_id": a, "group_id": "g1"})["status"] == "ACCEPTED"
    cmd(store, sid, "SET_PARTICIPANT_GROUP", payload={"participant_id": b, "group_id": "g1"})
    assert store.get_participant(sid, a)["group_id"] == "g1"
    assert "g1" in json.dumps(store.get_snapshot(sid)["participants"])
    group = cmd(store, sid, "TAKEOVER", payload={"scope": "GROUP", "scope_id": "g1"})
    assert group["status"] == "ACCEPTED"
    assert {store.get_participant(sid, p)["control_mode"] for p in (a, b)} == {"INSTRUCTOR_ACTIVE"}
    assert store.get_participant(sid, c)["control_mode"] == "AI_ACTIVE" and store.get_snapshot(sid)["control_mode"] == "AI_ACTIVE"
    state = store.get_snapshot(sid)["state_version"]
    blocked = store.execute_command(sid, "TUTOR_MESSAGE", "AI_TUTOR", "agent:mathbank_tutor", "t1", state, {"text": "x", "participant_id": a})
    assert blocked["error"]["code"] == "AI_NOT_IN_CONTROL"
    allowed = store.execute_command(sid, "TUTOR_MESSAGE", "AI_TUTOR", "agent:mathbank_tutor", "t2", state, {"text": "x", "participant_id": c})
    assert allowed["status"] == "ACCEPTED"
    assert cmd(store, sid, "TAKEOVER", payload={"scope": "GROUP", "scope_id": "g1"})["error"]["code"] == "ALREADY_TAKEN_OVER"
    group_events = [e for e in store.list_events(sid, 0, 500, "STUDENT", a)["events"]]
    assert all(e["audience"] != "INSTRUCTOR" for e in group_events)
    assert cmd(store, sid, "RELEASE", payload={"scope": "GROUP", "scope_id": "g1"})["status"] == "ACCEPTED"
    assert {store.get_participant(sid, p)["control_mode"] for p in (a, b)} == {"AI_ACTIVE"}
    one = cmd(store, sid, "TAKEOVER", payload={"scope": "STUDENT", "scope_id": c})
    assert one["status"] == "ACCEPTED" and store.get_participant(sid, c)["control_mode"] == "INSTRUCTOR_ACTIVE"
    assert cmd(store, sid, "TAKEOVER", payload={"scope": "GROUP", "scope_id": "nobody"})["error"]["code"] == "ALREADY_TAKEN_OVER"
    assert cmd(store, sid, "TAKEOVER", payload={"scope": "TEAM"})["error"]["code"] == "INVALID_SCOPE"
    done = cmd(store, sid, "COMPLETE")                                                       # completing ends open takeovers
    assert done["status"] == "ACCEPTED" and not items(sid, "TAKEOVER_ACTIVE#")
    assert all(t["ended_at"] for t in store.list_takeovers(sid))


def test_participants_can_be_regrouped_and_removed(store):
    sid = started(store)
    st, a = join(store, sid)
    assert cmd(store, sid, "SET_PARTICIPANT_GROUP", payload={"participant_id": a, "group_id": "x" * 41})["error"]["code"] == "INVALID_GROUP"
    cmd(store, sid, "SET_PARTICIPANT_GROUP", payload={"participant_id": a, "group_id": "g"})
    cmd(store, sid, "SET_PARTICIPANT_GROUP", payload={"participant_id": a, "group_id": None})
    assert store.get_participant(sid, a)["group_id"] is None
    assert cmd(store, sid, "SET_PARTICIPANT_GROUP", payload={"participant_id": "instructor:alice", "group_id": "g"})["error"]["code"] == "PARTICIPANT_NOT_FOUND"
    assert cmd(store, sid, "REMOVE_PARTICIPANT", payload={"participant_id": a})["event"]["event_type"] == "participant.removed"
    assert store.get_participant(sid, a) is None
    removed = store.execute_command(sid, "QUESTION_ASK", "STUDENT", a, "q9", None, {"text": "?"})
    assert removed["error"]["code"] == "NOT_A_PARTICIPANT"
    with pytest.raises(LiveError) as e:
        store.join_session(store.get_snapshot(sid)["join_code"], st, None)
    assert e.value.code == "PARTICIPANT_REMOVED"
    assert a not in json.dumps(store.get_snapshot(sid)["participants"])


def test_the_tutor_context_has_no_solutions_or_identities(store):
    sid = started(store)
    _, a = join(store, sid)
    cmd(store, sid, "OPEN_ACTIVITY", payload={"definition": {"activity_type": "LIVE_POLL", "prompt": "Pick", "options": [
        {"key": "A", "label": "x"}, {"key": "B", "label": "y"}], "correctness_policy": {"correct_option": "A"}}})
    store.execute_command(sid, "QUESTION_ASK", "STUDENT", a, "q1", None, {"text": "what is a chord?"})
    context = store.get_tutor_context(sid, a)
    dumped = json.dumps(context, default=str)
    assert "correct_option" not in dumped and "correctness_policy" not in dumped and "student:" not in dumped.replace(a, "")
    assert context["ai_in_control"] is True and context["session"]["activity"]["prompt"] == "Pick"
    assert [r["event_type"] for r in context["recent"]][-1] == "activity.opened"
    assert "QUESTION" not in dumped
