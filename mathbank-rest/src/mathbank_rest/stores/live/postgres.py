"""``live`` store on PostgreSQL: today's SQL, called through ``live_runtime`` / ``authoring`` at call time (behaviour unchanged).

The operations the DynamoDB design adds (admin lists, past activity runs, raw responses, takeover history, learner
self-lists, plan PATCH/DELETE/chat lists, optimistic ``expected_revision``) have no PostgreSQL implementation: they answer
501 here, which is the documented state of the PostgreSQL path until it retires (requirement 71 WP11).
"""
from __future__ import annotations

from collections.abc import Callable
from typing import NoReturn

from sqlalchemy import text

from mathbank_rest import authoring, live_runtime, widgets
from mathbank_rest.db.postgres import engine
from mathbank_rest.micro_course_service import record_audit_event
from mathbank_rest.stores.errors import StoreNotImplemented

_SPEC_COLS = ("widget_spec_id::text AS widget_spec_id, widget_type, spec_version, title, spec, lifecycle, persistence, "
              "live_session_id::text AS live_session_id, source_type, source_lineage, validation, content_hash, "
              "created_by, created_at, expires_at, reviewed_by, reviewed_at")


def _dynamodb_only(what: str) -> NoReturn:
    raise StoreNotImplemented(f"{what} is available on the dynamodb live store only", context="live", backend="postgres")


class PostgresLiveStore:
    backend = "postgres"

    # ------------------------------------------------------------------ sessions
    def create_session(self, body: dict, actor: str = "admin") -> dict:
        with engine.begin() as conn:
            return live_runtime._jsonable(live_runtime.create_session(conn, body, actor))

    def list_sessions(self, limit: int = 50, *, actor_id: str | None = None) -> list[dict]:
        with engine.begin() as conn:
            return live_runtime.list_sessions(conn, limit)

    def list_admin_sessions(self, *, status: str | None = None, q: str | None = None, limit: int = 50) -> list[dict]:
        _dynamodb_only("the admin session list")

    def join_session(self, join_code: str, student_id: str, display_name: str | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.join_session(conn, join_code, student_id, display_name)

    def get_participant(self, sid: str, participant_id: str) -> dict | None:
        with engine.begin() as conn:
            return live_runtime.participant(conn, sid, participant_id)

    def get_staff_access(self, sid: str, actor_id: str) -> None:
        return None

    def get_snapshot(self, sid: str, role: str = "INSTRUCTOR", participant_id: str | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.snapshot(conn, sid, role, participant_id)

    def list_events(self, sid: str, after_sequence: int = 0, limit: int = 500, role: str = "INSTRUCTOR",
                    participant_id: str | None = None, group_id: str | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.list_events(conn, sid, after_sequence, limit, role, participant_id, group_id)

    def get_time_state(self, sid: str) -> dict:
        with engine.begin() as conn:
            return live_runtime._jsonable(live_runtime.time_state(live_runtime.get_session(conn, sid)))

    def get_realtime_head(self, sid: str) -> dict:
        with engine.begin() as conn:
            s = live_runtime.get_session(conn, sid)
        return {"state_version": int(s["state_version"]), "last_sequence": int(s["last_sequence"])}

    def execute_command(self, sid: str, command_type: str, actor_type: str, actor_id: str | None, client_command_id: str,
                        expected_session_version: int | None, payload: dict | None = None,
                        correlation_id: str | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.execute_command(conn, sid, command_type, actor_type, actor_id, client_command_id,
                                                expected_session_version, payload, correlation_id)

    # ------------------------------------------------------------------ activities
    def create_activity_definition(self, body: dict, actor: str) -> dict:
        with engine.begin() as conn:
            return live_runtime.create_activity_definition(conn, body, actor)

    def get_activity_aggregate(self, sid: str, instance_id: str) -> dict:
        with engine.begin() as conn:
            owned = conn.execute(text(
                "SELECT 1 FROM activity.instance WHERE activity_instance_id::text = :i AND live_session_id::text = :s"),
                {"i": instance_id, "s": sid}).first()
            if not owned:
                raise live_runtime.LiveError(404, "ACTIVITY_NOT_FOUND", "activity instance not found")
            return live_runtime.aggregate(conn, instance_id)

    def list_session_activities(self, sid: str) -> list[dict]:
        _dynamodb_only("the list of activity runs")

    def list_activity_responses(self, sid: str, instance_id: str) -> list[dict]:
        _dynamodb_only("the raw activity responses")

    # ------------------------------------------------------------------ recommendations, handoff, tutor
    def propose_ai_action(self, sid: str, action: dict, rationale: str, based_on_version: int, source: str = "AI_TUTOR",
                          participant_id: str | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.propose_ai_action(conn, sid, action, rationale, based_on_version, source, participant_id)

    def list_recommendations(self, sid: str, status: str | None = None) -> list[dict]:
        with engine.begin() as conn:
            return live_runtime.list_recommendations(conn, sid, status)

    def decide_recommendation(self, sid: str, rid: str, decision: str, actor: str,
                              expected_session_version: int | None) -> dict:
        with engine.begin() as conn:
            return live_runtime.decide_recommendation(conn, sid, rid, decision, actor, expected_session_version)

    def instructor_nl(self, sid: str, message: str, actor: str, auto_apply: bool = False,
                      expected_session_version: int | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.instructor_nl(conn, sid, message, actor, auto_apply, expected_session_version)

    def get_handoff_packet(self, sid: str, scope: str, scope_id: str) -> dict:
        with engine.begin() as conn:
            return live_runtime.handoff_packet(conn, live_runtime.get_session(conn, sid), scope, scope_id)

    def get_tutor_context(self, sid: str, participant_id: str | None = None) -> dict:
        with engine.begin() as conn:
            return live_runtime.tutor_context(conn, sid, participant_id)

    def list_takeovers(self, sid: str) -> list[dict]:
        _dynamodb_only("the takeover history")

    def list_commands(self, sid: str, status: str | None = None, include_packet: bool = False, limit: int = 100) -> list[dict]:
        _dynamodb_only("the command audit")

    def list_learner_live_sessions(self, student_id: str, limit: int = 50) -> list[dict]:
        _dynamodb_only("the learner live-session list")

    def list_learner_live_activities(self, student_id: str, limit: int = 50) -> list[dict]:
        _dynamodb_only("the learner live-activity list")

    # ------------------------------------------------------------------ widget specs
    def store_widget_spec(self, spec: dict, source_type: str, actor: str, sid: str | None = None,
                          audience: str = "STUDENT") -> dict:
        with engine.begin() as conn:
            return live_runtime.store_widget_spec(conn, spec, source_type, actor, sid, audience)

    def get_widget_validation(self, spec: dict, audience: str = "STUDENT") -> dict:
        with engine.begin() as conn:
            return widgets.validate(spec, live_runtime._ref_checker(conn), audience)

    def list_widget_specs(self, lifecycle: str | None = None, persistence: str | None = None, limit: int = 50) -> list[dict]:
        with engine.begin() as conn:
            rows = conn.execute(text(
                f"SELECT {_SPEC_COLS} FROM visual.widget_spec WHERE (CAST(:l AS text) IS NULL OR lifecycle = :l) "
                "AND (CAST(:p AS text) IS NULL OR persistence = :p) ORDER BY created_at DESC LIMIT :n"),
                {"l": lifecycle, "p": persistence, "n": limit}).mappings().all()
            return [live_runtime._jsonable(dict(r)) for r in rows]

    def get_widget_spec(self, spec_id: str, role: str, student_id: str | None = None) -> dict:
        with engine.begin() as conn:
            row = conn.execute(text(f"SELECT {_SPEC_COLS} FROM visual.widget_spec WHERE widget_spec_id::text = :i"),
                               {"i": spec_id}).mappings().first()
            if not row:
                raise live_runtime.LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found")
            if role == "ADMIN":
                return live_runtime._jsonable(dict(row))
            if row["lifecycle"] in ("REJECTED", "EXPIRED"):
                raise live_runtime.LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found")
            if row["persistence"] != "STATIC" and not (row["live_session_id"] and conn.execute(text(
                    "SELECT 1 FROM live.participant WHERE live_session_id = CAST(:s AS uuid) "
                    "AND student_id = CAST(:st AS uuid) LIMIT 1"),
                    {"s": row["live_session_id"], "st": student_id}).first()):
                raise live_runtime.LiveError(403, "WIDGET_FORBIDDEN", "widget spec belongs to another session")
            learner_view = {k: v for k, v in dict(row).items() if k not in ("created_by", "reviewed_by", "reviewed_at")}
            return live_runtime._jsonable(learner_view)

    def review_widget_spec(self, spec_id: str, decision: str, actor_id: str) -> dict:
        transitions = {"NOMINATE": ("PROMOTION_CANDIDATE", None), "PROMOTE": ("PROMOTED_TO_TEMPLATE", "STATIC"),
                       "REJECT": ("REJECTED", None)}
        with engine.begin() as conn:
            row = conn.execute(text("SELECT lifecycle FROM visual.widget_spec WHERE widget_spec_id::text = :i FOR UPDATE"),
                               {"i": spec_id}).first()
            if not row:
                raise live_runtime.LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found")
            if decision == "PROMOTE" and row[0] != "PROMOTION_CANDIDATE":
                raise live_runtime.LiveError(409, "NOT_A_CANDIDATE", "nominate the widget before promoting it")
            lifecycle, persistence = transitions[decision]
            if row[0] == lifecycle:
                raise live_runtime.LiveError(409, "ALREADY_REVIEWED", f"widget spec is already {lifecycle}")
            updated = conn.execute(text(
                "UPDATE visual.widget_spec SET lifecycle = :l, persistence = COALESCE(:p, persistence), "
                "expires_at = CASE WHEN :p = 'STATIC' THEN NULL ELSE expires_at END, reviewed_by = :r, reviewed_at = now() "
                "WHERE widget_spec_id::text = :i"), {"l": lifecycle, "p": persistence, "r": actor_id, "i": spec_id}).rowcount
            if updated != 1:
                raise live_runtime.LiveError(409, "REVIEW_NOT_APPLIED", "widget spec was not updated")
            record_audit_event(conn, "ADMIN", actor_id, decision, "widget_spec", spec_id,
                               before_state={"lifecycle": row[0]},
                               after_state={"lifecycle": lifecycle, "persistence": persistence or "unchanged"})
            return {"widget_spec_id": spec_id, "lifecycle": lifecycle, "persistence": persistence or "unchanged"}

    # ------------------------------------------------------------------ presentation plans and the admin chat
    def list_plans(self, limit: int = 100, *, status: str | None = None, q: str | None = None,
                   plan_key: str | None = None) -> list[dict]:
        with engine.begin() as conn:
            plans = authoring.list_plans(conn, limit)
        return [p for p in plans if (not status or p["status"] == status) and (not plan_key or p["plan_key"] == plan_key)
                and (not q or q.lower() in (p["title"] or "").lower())]

    def create_plan(self, body: dict, actor: str = "admin") -> dict:
        with engine.begin() as conn:
            return authoring.create_plan(conn, body, actor)

    def get_plan(self, plan_id: str) -> dict:
        with engine.begin() as conn:
            return authoring.get_plan(conn, plan_id)

    def update_plan(self, plan_id: str, body: dict, expected_revision: int | None = None) -> dict:
        _dynamodb_only("PATCH of a plan's title and description")

    def update_plan_topics(self, plan_id: str, topics: list[dict], expected_revision: int | None = None) -> dict:
        if expected_revision is not None:
            _dynamodb_only("expected_revision")
        with engine.begin() as conn:
            return authoring.update_topics(conn, plan_id, topics)

    def update_plan_timing(self, plan_id: str, body: dict, expected_revision: int | None = None) -> dict:
        if expected_revision is not None:
            _dynamodb_only("expected_revision")
        with engine.begin() as conn:
            return authoring.update_timing(conn, plan_id, body)

    def approve_plan(self, plan_id: str, actor: str = "admin") -> dict:
        with engine.begin() as conn:
            return authoring.approve_plan(conn, plan_id)

    def publish_plan(self, plan_id: str, actor: str = "admin") -> dict:
        with engine.begin() as conn:
            return authoring.publish_plan(conn, plan_id)

    def new_plan_version(self, plan_id: str, actor: str = "admin") -> dict:
        with engine.begin() as conn:
            return authoring.new_version(conn, plan_id, actor)

    def delete_plan(self, plan_id: str) -> dict:
        _dynamodb_only("deleting an unused draft plan")

    def list_plan_chats(self, plan_id: str) -> list[dict]:
        _dynamodb_only("the chats of a plan")

    def list_plan_sessions(self, plan_id: str) -> list[dict]:
        _dynamodb_only("the live sessions of a plan")

    def create_chat(self, plan_id: str, actor: str = "admin") -> dict:
        with engine.begin() as conn:
            return authoring.create_chat(conn, plan_id, actor)

    def get_chat(self, chat_id: str) -> dict:
        with engine.begin() as conn:
            return authoring.get_chat(conn, chat_id)

    def list_chat_messages(self, chat_id: str, after_id: int = 0, limit: int = 200) -> list[dict]:
        with engine.begin() as conn:
            messages = authoring.get_chat(conn, chat_id)["messages"]
        return [m for m in messages if m["message_id"] > after_id][:limit]

    def post_chat_message(self, chat_id: str, content: str,
                          llm_parser: Callable[[str, dict], list[dict]] | None = None) -> dict:
        with engine.begin() as conn:
            return authoring.post_message(conn, chat_id, content, llm_parser)

    def list_patches(self, chat_id: str) -> list[dict]:
        with engine.begin() as conn:
            return authoring.list_patches(conn, chat_id)

    def decide_patch(self, chat_id: str, patch_id: str, action: str, actor: str = "admin",
                     operations: list[dict] | None = None) -> dict:
        with engine.begin() as conn:
            return authoring.decide_patch(conn, chat_id, patch_id, action, actor, operations)
