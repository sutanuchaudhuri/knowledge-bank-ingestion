"""WP7: the refined ``mb-live`` models accept every item the MIGRATION writes (``mathbank-db/aws/dynamo/specs/live.py`` fed with
synthetic source rows, post-processed like the engine does) and reproduce it exactly, so the store can read migrated sessions, plans and
chats, and write items of the same shape. Skipped when ``mathbank-db`` cannot be imported."""
from __future__ import annotations

import datetime as dt
import sys
import uuid
from pathlib import Path

import pytest

from mathbank_rest.models import base
from mathbank_rest.models.manual import live_runtime  # noqa: F401  (registers the refinements)
from mathbank_rest.models.validate import same
from mathbank_rest.stores import ddb

DB_ROOT = Path(__file__).resolve().parents[3] / "mathbank-db"


def _load():
    sys.path.insert(0, str(DB_ROOT))
    try:
        from aws import common
        from aws.dynamo.specs import live
    except ImportError:
        return None
    finally:
        sys.path.remove(str(DB_ROOT))
    return common, live


SPECS = _load()
pytestmark = pytest.mark.skipif(SPECS is None, reason="mathbank-db is not importable")


def u() -> uuid.UUID:
    return uuid.uuid4()


def ts(day: int, micro: int = 123456) -> dt.datetime:
    return dt.datetime(2026, 10, day, 12, 30, 15, micro, tzinfo=dt.UTC)


def emit(transform, row: dict) -> list[dict]:
    common = SPECS[0]
    out = []
    for raw in transform(row) or ():
        item = common.clean_item(raw)
        for k in [k for k in item if k.startswith("GSI") and k.endswith(("PK", "SK")) and item[k] in ("", None)]:
            del item[k]
        out.append(ddb.decode(item))
    return out


def samples():
    live = SPECS[1]
    sid, plan, chat, aid, student, wspec = u(), u(), u(), u(), u(), u()
    topics = [{"ordinal": 0, "title": "A", "planned_seconds": 300, "required": True, "scenes": []}]
    rows = []

    def add(transform, row):
        rows.extend(emit(transform, row))

    base_session = {
        "live_session_id": sid, "plan_id": None, "title": "T", "join_code": "ABC234", "status": "COMPLETED", "control_mode": "AI_ACTIVE",
        "controller": None, "agent_locked": False, "state_version": 4, "last_sequence": 9, "current_topic_index": 0,
        "current_scene_index": 0, "course_limit_seconds": 600, "interaction_buffer_seconds": 0, "hard_limit": False,
        "extension_seconds": 0, "started_at": ts(1), "paused_at": None, "paused_total_seconds": 0, "topic_started_at": ts(1),
        "completed_at": ts(2), "stage_activity": {"activity_instance_id": str(aid), "activity_id": str(u()), "activity_type": "LIVE_POLL",
                                                  "prompt": "p", "options": [{"id": "A", "label": "x"}], "status": "OPEN",
                                                  "correct_option": "A"},
        "created_by": "instructor:instructor:alice", "created_at": ts(1), "updated_at": ts(2), "topics": topics, "plan_version": None,
        "open_activity_instance_id": aid}
    add(live.session_items, base_session)
    add(live.session_items, {**base_session, "live_session_id": u(), "plan_id": plan, "plan_version": 2, "status": "ACTIVE",
                             "controller": "instructor:bob", "paused_at": ts(3), "completed_at": None, "stage_activity": None,
                             "open_activity_instance_id": None, "join_code": "ZZZ999"})
    add(live.seq_item, {"live_session_id": sid, "source_last_sequence": 9, "last_sequence": 9, "event_count": 9, "min_sequence": 1})
    add(live.part_item, {"live_session_id": sid, "participant_id": f"student:{student}", "role": "STUDENT", "student_id": student,
                         "display_name": "Ada", "group_id": "g1", "control_mode": "AI_ACTIVE", "confused": False, "joined_at": ts(1),
                         "last_seen_at": ts(2), "norm_dupes": 1})
    add(live.part_item, {"live_session_id": sid, "participant_id": "instructor:instructor:alice", "role": "INSTRUCTOR", "student_id": None,
                         "display_name": "alice", "group_id": None, "control_mode": "AI_ACTIVE", "confused": False, "joined_at": ts(1),
                         "last_seen_at": ts(2), "norm_dupes": 1})
    add(live.evt_item, {"live_session_id": sid, "sequence": 3, "event_id": u(), "event_type": "student.question", "session_version": 2,
                        "correlation_id": "c", "causation_id": "c", "actor_type": "STUDENT", "actor_id": f"student:{student}",
                        "audience": "INSTRUCTOR", "audience_id": None, "payload": {"text": "why?"}, "created_at": ts(1)})
    add(live.cmd_item, {"live_session_id": sid, "client_command_id": "c1", "command_type": "START", "actor_type": "INSTRUCTOR",
                        "actor_id": "instructor:instructor:alice", "status": "ACCEPTED", "result": {"status": "ACCEPTED"}, "created_at": ts(1)})
    add(live.topicrun_item, {"live_session_id": sid, "topic_index": 0, "title": "A", "planned_seconds": 300, "started_at": ts(1),
                             "ended_at": ts(2), "actual_seconds": 100, "status": "DONE"})
    add(live.rec_item, {"recommendation_id": u(), "live_session_id": sid, "source": "AI_TUTOR", "action": {"command_type": "NEXT"},
                        "rationale": "r", "based_on_version": 2, "status": "PROPOSED", "decided_by": None, "decided_at": None, "created_at": ts(1)})
    add(live.takeover_items, {"takeover_id": u(), "live_session_id": sid, "scope": "SESSION", "scope_id": "*", "instructor": "instructor:bob",
                              "handoff_packet": {"x": 1}, "started_at": ts(1), "ended_at": None, "active_rank": 1})
    act = {"activity_instance_id": aid, "live_session_id": sid, "activity_id": u(), "status": "REVEALED", "anonymous": True,
           "opened_by": "instructor:alice", "opened_at": ts(1), "closes_at": ts(1, 999), "closed_at": ts(2), "activity_type": "LIVE_POLL",
           "prompt": "p", "options": [{"key": "A", "label": "x"}, "bare string"], "correctness_policy": {"correct_index": 0},
           "estimated_seconds": 60, "persistence_mode": "SESSION", "definition_source_type": "INSTRUCTOR_CREATED",
           "definition_status": "ACTIVE", "revealed_at": ts(2)}
    add(live.act_item, act)
    add(live.act_item, {**act, "activity_instance_id": u(), "correctness_policy": {"numeric_answer": 2.5}, "status": "OPEN", "revealed_at": None})
    add(live.resp_item, {"response_id": u(), "activity_instance_id": aid, "live_session_id": sid, "participant_id": f"student:{student}",
                         "response": {"option": ["A", "B"], "text": None}, "confidence": 3, "is_correct": None, "client_command_id": "c",
                         "submitted_at": ts(1)})
    spec = {"widget_type": "GEOMETRY_DIAGRAM", "version": "1", "title": "t", "data_refs": {}, "config": {"elements": [], "extra": [1]},
            "interaction": {"zoom": True}, "persistence": "SESSION", "source_lineage": {"template_id": "T"}}
    add(live.wspec_item, {"widget_spec_id": wspec, "widget_type": "GEOMETRY_DIAGRAM", "spec_version": "1", "title": "t", "spec": spec,
                          "lifecycle": "SHOWN", "persistence": "SESSION", "live_session_id": sid, "source_type": "INSTRUCTOR_CREATED",
                          "source_lineage": {"template_id": "T"}, "validation": {"errors": [], "warnings": ["w"]}, "content_hash": "h" * 64,
                          "created_by": "instructor:alice", "created_at": ts(1), "expires_at": None, "reviewed_by": None, "reviewed_at": None})
    add(live.widget_item, {"live_session_id": sid, "widget_instance_id": "w-1", "widget_spec_id": wspec, "state": {"operations": []},
                           "state_version": 2, "visible": True, "updated_at": ts(2), "stage_spec": spec, "wspec_spec": None})
    add(live.plan_item, {"plan_id": plan, "plan_key": "k", "version": 2, "parent_plan_id": None, "title": "P", "description": None,
                         "status": "APPROVED", "course_limit_seconds": 600, "interaction_buffer_seconds": 0, "hard_limit": False,
                         "created_by": "admin", "created_at": ts(1), "updated_at": ts(2), "approved_at": ts(2), "published_at": None,
                         "topics": [{"topic_id": str(u()), **topics[0], "concept": None, "problem_ref": None, "min_seconds": None,
                                     "max_seconds": None}], "session_count": 1})
    add(live.plankey_items, {"plan_key": "k", "max_version": 2, "published_plan_id": plan, "published_version": 2, "editable_plan_id": u(),
                             "editable_version": 3})
    add(live.chat_item, {"chat_session_id": chat, "plan_id": plan, "actor": "admin", "created_at": ts(1), "last_message_seq": 2})
    add(live.msg_item, {"source_message_id": 17, "chat_session_id": chat, "role": "ADMIN", "content": "hi", "patch_id": None,
                        "created_at": ts(1), "message_seq": 1})
    add(live.patch_item, {"patch_id": u(), "chat_session_id": chat, "plan_id": plan, "summary": "s", "operations": [{"op": "ADD_TOPIC"}],
                          "impact": {"valid": True}, "validation": {"valid": True}, "proposer": "DETERMINISTIC_PARSER", "status": "PROPOSED",
                          "result_plan_id": None, "decided_by": None, "decided_at": None, "created_at": ts(1)})
    return rows


@pytest.mark.parametrize("item", samples(), ids=lambda i: f"{i['type']}:{i['SK'][:24]}")
def test_every_migrated_shape_validates_and_round_trips(item):
    model = base.model_for("live", item["type"])
    if item["type"] != "EVT":                       # the generated EVT model is already the right contract (append-only log)
        assert model.__module__ == live_runtime.__name__, f"{item['type']} is not refined by models/manual/live_runtime.py"
    parsed = model.from_item(item)
    out = parsed.to_item()
    assert same(out, item), (out, item)


def test_every_live_item_type_has_a_refined_model():
    refined = {m.TYPE for m in live_runtime.ITEM_MODELS}
    generated = {t for (ctx, t) in base.ITEM_MODELS if ctx == "live"}
    assert generated - {"EVT"} <= refined, generated - refined
