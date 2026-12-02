"""Contract of the ``live`` store (requirement 71 WP7, design C3): live sessions, activity runs, runtime widget specs and
presentation-plan authoring.

Both backends raise the domain errors the routers already map (``live_runtime.LiveError`` and ``authoring.AuthoringError``,
HTTP status and ``{code, message, ...}`` detail unchanged) plus the store errors of ``stores.errors`` for infrastructure
conditions. A method whose name starts with a read prefix (``get_``, ``list_`` ...) never writes: that is what the cutover
``frozen`` mode serves while it rejects every other method.

Rejected commands are *committed* (a receipt, no state change) and returned as ``{"status": "REJECTED", "error": {...}}``;
the router turns that into the HTTP error, so a retry with the same ``client_command_id`` is idempotent on either backend.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol


class LiveStore(Protocol):
    backend: str

    # ------------------------------------------------------------------ sessions
    def create_session(self, body: dict, actor: str = "admin") -> dict: ...

    def list_sessions(self, limit: int = 50, *, actor_id: str | None = None) -> list[dict]:
        """Sessions newest first. DynamoDB scopes a named instructor to the sessions they staff; the service identity
        (``instructor:admin``, no ``X-Actor-Id``) sees every session."""

    def list_admin_sessions(self, *, status: str | None = None, q: str | None = None, limit: int = 50) -> list[dict]: ...

    def join_session(self, join_code: str, student_id: str, display_name: str | None = None) -> dict: ...

    def get_participant(self, sid: str, participant_id: str) -> dict | None:
        """The participant, ``None`` when unknown or removed."""

    def get_staff_access(self, sid: str, actor_id: str) -> None:
        """Raises ``LiveError(403, NOT_SESSION_STAFF)`` unless the actor staffs the session (service identity: always)."""

    def get_snapshot(self, sid: str, role: str = "INSTRUCTOR", participant_id: str | None = None) -> dict: ...

    def list_events(self, sid: str, after_sequence: int = 0, limit: int = 500, role: str = "INSTRUCTOR",
                    participant_id: str | None = None, group_id: str | None = None) -> dict:
        """``{events, last_sequence, next_after}``: the gateway cursor. ``next_after`` advances past events the caller may not see."""

    def get_time_state(self, sid: str) -> dict: ...

    def get_realtime_head(self, sid: str) -> dict:
        """``{state_version, last_sequence}`` of the session."""

    def execute_command(self, sid: str, command_type: str, actor_type: str, actor_id: str | None, client_command_id: str,
                        expected_session_version: int | None, payload: dict | None = None,
                        correlation_id: str | None = None) -> dict: ...

    # ------------------------------------------------------------------ activities
    def create_activity_definition(self, body: dict, actor: str) -> dict: ...

    def get_activity_aggregate(self, sid: str, instance_id: str) -> dict: ...

    def list_session_activities(self, sid: str) -> list[dict]: ...

    def list_activity_responses(self, sid: str, instance_id: str) -> list[dict]: ...

    # ------------------------------------------------------------------ recommendations, handoff, tutor
    def propose_ai_action(self, sid: str, action: dict, rationale: str, based_on_version: int, source: str = "AI_TUTOR",
                          participant_id: str | None = None) -> dict: ...

    def list_recommendations(self, sid: str, status: str | None = None) -> list[dict]: ...

    def decide_recommendation(self, sid: str, rid: str, decision: str, actor: str,
                              expected_session_version: int | None) -> dict: ...

    def instructor_nl(self, sid: str, message: str, actor: str, auto_apply: bool = False,
                      expected_session_version: int | None = None) -> dict: ...

    def get_handoff_packet(self, sid: str, scope: str, scope_id: str) -> dict: ...

    def get_tutor_context(self, sid: str, participant_id: str | None = None) -> dict: ...

    def list_takeovers(self, sid: str) -> list[dict]: ...

    def list_commands(self, sid: str, status: str | None = None, include_packet: bool = False, limit: int = 100) -> list[dict]: ...

    def list_learner_live_sessions(self, student_id: str, limit: int = 50) -> list[dict]: ...

    def list_learner_live_activities(self, student_id: str, limit: int = 50) -> list[dict]: ...

    # ------------------------------------------------------------------ widget specs
    def store_widget_spec(self, spec: dict, source_type: str, actor: str, sid: str | None = None,
                          audience: str = "STUDENT") -> dict: ...

    def get_widget_validation(self, spec: dict, audience: str = "STUDENT") -> dict:
        """``widgets.validate`` with the store's reference checker (problems and problem images)."""

    def list_widget_specs(self, lifecycle: str | None = None, persistence: str | None = None, limit: int = 50) -> list[dict]: ...

    def get_widget_spec(self, spec_id: str, role: str, student_id: str | None = None) -> dict:
        """Staff (``ADMIN``) see everything; a student only a spec of a session they joined or a library spec."""

    def review_widget_spec(self, spec_id: str, decision: str, actor_id: str) -> dict: ...

    # ------------------------------------------------------------------ presentation plans and the admin chat
    def list_plans(self, limit: int = 100, *, status: str | None = None, q: str | None = None,
                   plan_key: str | None = None) -> list[dict]: ...

    def create_plan(self, body: dict, actor: str = "admin") -> dict: ...

    def get_plan(self, plan_id: str) -> dict: ...

    def update_plan(self, plan_id: str, body: dict, expected_revision: int | None = None) -> dict: ...

    def update_plan_topics(self, plan_id: str, topics: list[dict], expected_revision: int | None = None) -> dict: ...

    def update_plan_timing(self, plan_id: str, body: dict, expected_revision: int | None = None) -> dict: ...

    def approve_plan(self, plan_id: str, actor: str = "admin") -> dict: ...

    def publish_plan(self, plan_id: str, actor: str = "admin") -> dict: ...

    def new_plan_version(self, plan_id: str, actor: str = "admin") -> dict: ...

    def delete_plan(self, plan_id: str) -> dict: ...

    def list_plan_chats(self, plan_id: str) -> list[dict]: ...

    def list_plan_sessions(self, plan_id: str) -> list[dict]: ...

    def create_chat(self, plan_id: str, actor: str = "admin") -> dict: ...

    def get_chat(self, chat_id: str) -> dict: ...

    def list_chat_messages(self, chat_id: str, after_id: int = 0, limit: int = 200) -> list[dict]: ...

    def post_chat_message(self, chat_id: str, content: str,
                          llm_parser: Callable[[str, dict], list[dict]] | None = None) -> dict: ...

    def list_patches(self, chat_id: str) -> list[dict]: ...

    def decide_patch(self, chat_id: str, patch_id: str, action: str, actor: str = "admin",
                     operations: list[dict] | None = None) -> dict: ...
