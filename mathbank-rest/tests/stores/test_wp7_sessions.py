"""WP7: live sessions on mb-live (moto): lifecycle, the SEQ-ordered event log and gateway cursor, command receipts bound to the
actor, optimistic versions, concurrency, per-session staff scoping, time and navigation (design C3 §2-§4)."""
from __future__ import annotations

import uuid

import pytest
from wp7_support import ALICE, BOB, SERVICE, cmd, items, join, live_table, race_once, started, store

from mathbank_rest.live_runtime import LiveError
from mathbank_rest.stores import ddb
from mathbank_rest.stores.live import core


def seqs(sid):
    return [int(i["sequence"]) for i in items(sid, "EVT#")]


def test_create_session_writes_the_c3_items_and_a_gap_free_first_event(store):
    s = store.create_session({"title": "Power of a point", "topics": [{"title": "A", "planned_seconds": 120},
                                                                       {"title": "B", "planned_seconds": 60}]}, ALICE)
    sid = s["session_id"]
    types = [i["type"] for i in items(sid)]
    assert sorted(types) == sorted(["SESSION", "SEQ", "STAFF", "PART", "TOPICRUN", "TOPICRUN", "EVT"])
    assert s["status"] == "SCHEDULED" and s["course_limit_seconds"] == 180 and s["last_sequence"] == 1
    assert ddb.get_item("live", f"JOINCODE#{s['join_code']}", "JOINCODE")["live_session_id"] == sid
    part = next(i for i in items(sid, "PART#"))
    assert part["participant_id"] == "instructor:alice"          # one prefix, not instructor:instructor: (LIV-S08)
    assert [e["event_type"] for e in store.list_events(sid)["events"]] == ["session.created"]


def test_join_codes_are_unique_and_a_collision_retries(store, monkeypatch):
    first = store.create_session({"title": "a"}, ALICE)
    chars = iter(first["join_code"] + "ZZZZZZ")                               # first attempt collides, second is free
    monkeypatch.setattr("mathbank_rest.stores.live.sessions.secrets.choice", lambda alphabet: next(chars))
    second = store.create_session({"title": "b"}, ALICE)
    assert second["join_code"] == "ZZZZZZ" and second["join_code"] != first["join_code"]


def test_too_many_topics_is_a_422(store):
    with pytest.raises(LiveError) as e:
        store.create_session({"title": "x", "topics": [{"title": str(i), "planned_seconds": 1} for i in range(91)]}, ALICE)
    assert (e.value.status_code, e.value.code) == (422, "TOO_MANY_TOPICS")


def test_join_is_idempotent_and_emits_one_event(store):
    sid = started(store)
    st, pid = join(store, sid)
    code = store.get_snapshot(sid)["join_code"]
    again = store.join_session(code, st, "ignored")
    assert again["participant_id"] == pid and again["display_name"] == "Ada"
    assert [e["event_type"] for e in store.list_events(sid)["events"]].count("participant.joined") == 1
    with pytest.raises(LiveError) as e:
        store.join_session("NOPE99", st, None)
    assert e.value.code == "JOIN_CODE_NOT_FOUND"
    cmd(store, sid, "COMPLETE")
    with pytest.raises(LiveError) as e:
        store.join_session(code, str(uuid.uuid4()), "late")
    assert e.value.code == "SESSION_ENDED"


def test_events_are_sequence_ordered_and_the_cursor_is_a_key_range(store):
    sid = started(store)
    join(store, sid)
    cmd(store, sid, "PAUSE")
    cmd(store, sid, "RESUME")
    assert seqs(sid) == list(range(1, len(seqs(sid)) + 1))                 # gap-free, commit-ordered
    page = store.list_events(sid, 2, 2)
    assert [e["sequence"] for e in page["events"]] == [3, 4] and page["next_after"] == 4
    rest = store.list_events(sid, page["next_after"], 500)
    assert [e["sequence"] for e in rest["events"]] == list(range(5, rest["last_sequence"] + 1))
    assert store.list_events(sid, rest["last_sequence"], 10)["events"] == []
    head = store.get_realtime_head(sid)
    assert head["last_sequence"] == rest["last_sequence"]


def test_a_student_page_is_filled_with_visible_events_and_the_cursor_still_advances(store):
    sid = started(store)
    st, pid = join(store, sid)
    other_st, other_pid = join(store, sid)
    for _ in range(3):                                                       # events only the other student can see
        cmd(store, sid, "INSTRUCTOR_MESSAGE", payload={"text": "hi", "participant_id": other_pid})
    cmd(store, sid, "INSTRUCTOR_MESSAGE", payload={"text": "to all"})
    out = store.list_events(sid, 0, 3, role="STUDENT", participant_id=pid)
    assert [e["sequence"] for e in out["events"]] == [1, 2, 3] and out["next_after"] == 3
    skipping = store.list_events(sid, 4, 1, role="STUDENT", participant_id=pid)   # 5-7 are not theirs: not a short or empty page
    assert [e["event_type"] for e in skipping["events"]] == ["instructor.message"] and skipping["next_after"] == 8
    everything = store.list_events(sid, 0, 500, role="STUDENT", participant_id=pid)
    assert all(e["audience"] == "SESSION" or e.get("audience_id") == pid for e in everything["events"])
    assert "hi" not in str(everything["events"])
    staff = store.list_events(sid, 0, 500)
    assert everything["next_after"] == staff["next_after"] == staff["last_sequence"]


def test_commands_are_idempotent_per_actor_and_bound_to_the_request(store):
    sid = started(store)
    first = cmd(store, sid, "PAUSE", ccid="c-1")
    again = cmd(store, sid, "PAUSE", ccid="c-1")
    assert again["duplicate"] is True and again["event"]["event_id"] == first["event"]["event_id"]
    assert seqs(sid)[-1] == first["last_sequence"]                           # the retry wrote nothing
    with pytest.raises(LiveError) as e:                                      # same id, other request
        cmd(store, sid, "RESUME", ccid="c-1")
    assert (e.value.status_code, e.value.code) == (409, "IDEMPOTENCY_KEY_REUSED")
    # another actor with the same id has its own receipt namespace: it cannot read or replay Alice's result
    store.get_staff_access(sid, ALICE)
    bob = cmd(store, sid, "RESUME", SERVICE, ccid="c-1")
    assert bob["status"] == "ACCEPTED" and "duplicate" not in bob


def test_a_rejection_is_committed_as_a_receipt_and_consumes_no_sequence(store):
    sid = started(store)
    before = seqs(sid)
    snap = store.get_snapshot(sid)
    out = cmd(store, sid, "PAUSE", version=snap["state_version"] + 5, ccid="r-1")
    assert out["status"] == "REJECTED" and out["error"]["code"] == "STALE_VERSION" and out["error"]["http_status"] == 409
    assert seqs(sid) == before and store.get_snapshot(sid)["status"] == "ACTIVE"
    replay = cmd(store, sid, "PAUSE", version=snap["state_version"] + 5, ccid="r-1")
    assert replay["status"] == "REJECTED" and replay["duplicate"] is True
    rejected = store.list_commands(sid, "REJECTED")
    assert [c["client_command_id"] for c in rejected] == ["r-1"]
    assert not store.list_commands(sid, "ACCEPTED", include_packet=False)[0]["result"].get("handoff_packet")


def test_a_command_that_loses_the_sequence_race_is_retried_not_failed(store, monkeypatch):
    sid = started(store)
    (_, a), (_, b) = join(store, sid), join(store, sid)
    before = seqs(sid)[-1]
    rival = lambda: store.execute_command(sid, "QUESTION_ASK", "STUDENT", b, "rival", None, {"text": "first"})   # noqa: E731
    fired = race_once(monkeypatch, core, "commit", rival)      # the rival commits between our read of SEQ and our write
    mine = store.execute_command(sid, "QUESTION_ASK", "STUDENT", a, "mine", None, {"text": "second"})
    assert fired and mine["status"] == "ACCEPTED"
    assert mine["event"]["sequence"] == before + 2             # re-read after the lost CAS: it sits right behind the rival's event
    assert seqs(sid) == list(range(1, before + 3))             # gap-free, commit-ordered
    texts = [e["payload"]["text"] for e in store.list_events(sid, before, 10)["events"]]
    assert texts == ["first", "second"]


def test_a_receipt_written_by_a_rival_is_replayed_not_duplicated(store, monkeypatch):
    sid = started(store)
    _, a = join(store, sid)
    rival = lambda: store.execute_command(sid, "QUESTION_ASK", "STUDENT", a, "same-id", None, {"text": "x"})   # noqa: E731
    race_once(monkeypatch, core, "commit", rival)              # the same request, twice at once
    out = store.execute_command(sid, "QUESTION_ASK", "STUDENT", a, "same-id", None, {"text": "x"})
    assert out["status"] == "ACCEPTED" and out.get("duplicate") is True
    assert [e["event_type"] for e in store.list_events(sid, 0, 100)["events"]].count("student.question") == 1


def test_staff_must_staff_the_session_but_the_service_identity_reaches_all(store):
    sid = started(store)
    with pytest.raises(LiveError) as e:
        store.get_staff_access(sid, BOB)
    assert (e.value.status_code, e.value.code) == (403, "NOT_SESSION_STAFF")
    denied = cmd(store, sid, "PAUSE", BOB)
    assert denied["status"] == "REJECTED" and denied["error"]["code"] == "NOT_SESSION_STAFF"
    assert store.get_snapshot(sid)["status"] == "ACTIVE"
    assert cmd(store, sid, "PAUSE", SERVICE)["status"] == "ACCEPTED"
    store.get_staff_access(sid, SERVICE)
    assert [s["session_id"] for s in store.list_sessions(10, actor_id=ALICE)] == [sid]
    assert store.list_sessions(10, actor_id=BOB) == []
    assert sid in [s["session_id"] for s in store.list_sessions(10, actor_id=SERVICE)]
    assert sid in [s["session_id"] for s in store.list_admin_sessions(status="PAUSED")]
    assert store.list_admin_sessions(q="nomatch") == []


def test_students_may_only_send_student_commands_and_only_when_joined(store):
    sid = started(store)
    st, pid = join(store, sid)
    assert store.execute_command(sid, "NEXT", "STUDENT", pid, "s-1", None, {})["error"]["code"] == "FORBIDDEN_COMMAND"
    stranger = store.execute_command(sid, "QUESTION_ASK", "STUDENT", f"student:{uuid.uuid4()}", "s-2", None, {"text": "?"})
    assert stranger["error"]["code"] == "NOT_A_PARTICIPANT"
    assert store.execute_command(sid, "QUESTION_ASK", "STUDENT", pid, "s-3", None, {"text": "?"})["status"] == "ACCEPTED"
    cmd(store, sid, "PAUSE")
    assert store.execute_command(sid, "MARK_CONFUSED", "STUDENT", pid, "s-4", None, {})["status"] == "ACCEPTED"
    cmd(store, sid, "COMPLETE")
    assert store.execute_command(sid, "QUESTION_ASK", "STUDENT", pid, "s-5", None, {"text": "?"})["error"]["code"] == "SESSION_NOT_ACTIVE"


def test_ids_with_a_hash_cannot_forge_keys(store):
    sid = started(store)
    with pytest.raises(LiveError) as e:
        cmd(store, sid, "PAUSE", ccid="a#b")
    assert e.value.code == "INVALID_ID"


def test_navigation_time_and_topic_runs(store):
    sid = started(store, topics=[{"title": "A", "planned_seconds": 300}, {"title": "B", "planned_seconds": 300, "required": False},
                                 {"title": "C", "planned_seconds": 300}])
    runs = lambda: {r["SK"][-4:]: r["status"] for r in items(sid, "TOPICRUN#")}  # noqa: E731
    assert runs() == {"0000": "ACTIVE", "0001": "PENDING", "0002": "PENDING"}
    assert cmd(store, sid, "NEXT")["event"]["payload"]["topic"]["title"] == "B"
    assert runs() == {"0000": "DONE", "0001": "ACTIVE", "0002": "PENDING"}
    done = ddb.get_item("live", f"SESSION#{sid}", "TOPICRUN#0000")                  # time spent is recorded, active time excludes pauses
    assert done["actual_seconds"] >= 0 and 0 <= done["active_seconds"] <= done["actual_seconds"] and "ended_at" in done
    assert cmd(store, sid, "BACK")["event"]["event_type"] == "scene.changed"
    assert cmd(store, sid, "BACK")["error"]["code"] == "FIRST_TOPIC"
    skipped = cmd(store, sid, "SKIP", payload={"topic_index": 2})
    assert skipped["event"]["event_type"] == "topic.skipped" and runs()["0002"] == "SKIPPED"
    cmd(store, sid, "PAUSE")
    assert cmd(store, sid, "PAUSE")["error"]["code"] == "ALREADY_PAUSED"
    cmd(store, sid, "RESUME")
    assert cmd(store, sid, "RESUME")["error"]["code"] == "NOT_PAUSED"
    adj = cmd(store, sid, "EXTEND", payload={"seconds": 120})
    assert adj["event"]["payload"] == {"delta_seconds": 120, "extension_seconds": 120}
    assert cmd(store, sid, "SHORTEN", payload={"seconds": 100000})["error"]["code"] == "INVALID_SECONDS"
    assert cmd(store, sid, "EXTEND", payload={"seconds": 0})["error"]["code"] == "INVALID_SECONDS"
    t = store.get_time_state(sid)
    assert t["limit_seconds"] == 900 + 120 and t["current_topic_index"] == 0
    assert cmd(store, sid, "FORCE_SCENE", payload={"topic_index": 0, "scene_index": 3})["event"]["payload"]["scene_index"] == 3
    done = cmd(store, sid, "COMPLETE")
    assert done["event"]["event_type"] == "session.completed" and store.get_snapshot(sid)["status"] == "COMPLETED"
    assert cmd(store, sid, "NEXT")["error"]["code"] == "SESSION_ENDED"
    meta = items(sid, "META")[0]
    assert meta["status"] == "COMPLETED" and "completed_at" in meta


def test_start_rules_and_cancel(store):
    s = store.create_session({"title": "x"}, ALICE)
    sid = s["session_id"]
    assert cmd(store, sid, "NEXT")["error"]["code"] == "NOT_STARTED"
    cancelled = cmd(store, sid, "CANCEL")
    assert cancelled["event"]["event_type"] == "session.cancelled" and store.get_snapshot(sid)["status"] == "CANCELLED"
    assert cmd(store, sid, "CANCEL")["error"]["code"] == "SESSION_ENDED"
    other = started(store)
    assert cmd(store, other, "START")["error"]["code"] == "ALREADY_STARTED"


def test_every_session_item_validates_against_its_model(store):
    sid = started(store)
    join(store, sid)
    cmd(store, sid, "OPEN_ACTIVITY", payload={"definition": {"activity_type": "LIVE_POLL", "prompt": "p?",
                                                              "options": [{"key": "A", "label": "x"}, {"key": "B", "label": "y"}]}})
    parsed = core.parse(items(sid))
    assert {p.type for p in parsed} >= {"SESSION", "SEQ", "STAFF", "PART", "TOPICRUN", "EVT", "CMD", "ACT"}
    for raw, model in zip(items(sid), parsed, strict=True):
        assert ddb.decode(model.to_item(strict=False)).keys() >= {"PK", "SK", "type"}
