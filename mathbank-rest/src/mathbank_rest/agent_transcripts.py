"""Agent conversation transcripts (requirements/22_AGENT_SESSION_TRANSCRIPTS.md).

The ADK agent stores sessions/events in the framework-owned schema ``agent_sessions``. The project
table ``learner.agent_session_link`` maps a student to the agent sessions they own, so the whole
conversation can be rebuilt from ``agent_sessions.events.event_data`` for the student or an admin.

Read-only over ``agent_sessions``; the only write is the idempotent link upsert.

The links live in the learner store (``stores.get_store("learner")``: ``register_agent_link``, ``list_student_sessions``,
``list_all_sessions``, ``get_agent_link``). The ADK session store (``agent_sessions`` schema, moving to ``mb-agent-sessions`` in WP9)
is read only through ``adk_sessions``, the single seam WP9 replaces; the ``conn``-taking functions below are the PostgreSQL
implementation of the same operations.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text


def _iso_utc(value: datetime | None) -> str | None:
    """ADK stores naive UTC timestamps; emit explicit UTC so browsers don't treat them as local."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()

AGENT_SCHEMA = "agent_sessions"
DEFAULT_APP_NAME = "mathbank_tutor"
SURFACES = ("HOME_CHAT", "SOLVE_WORKSPACE", "OTHER")
TOOL_PAYLOAD_LIMIT = 2000
TUTOR_IDLE_EVENT = re.compile(r"\[Tutor idle:([0-9a-f-]{36}):(hint|explain)\]")


class TranscriptError(Exception):
    status_code = 400
    code = "BAD_REQUEST"


class NotFound(TranscriptError):
    status_code = 404
    code = "NOT_FOUND"


class Conflict(TranscriptError):
    status_code = 409
    code = "SESSION_OWNED_BY_ANOTHER_STUDENT"


def _agent_schema_present(conn) -> bool:
    return conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"{AGENT_SCHEMA}.events"}).scalar()


class PostgresAdkSessions:
    """Reads of the framework-owned ADK session store (``agent_sessions`` schema): the PostgreSQL implementation behind
    ``PostgresAgentSessionsStore`` (``AGENT_SESSIONS_STORE=postgres``, the default)."""

    @staticmethod
    def _engine():
        from mathbank_rest.db import postgres

        return postgres.engine

    def available(self) -> bool:
        with self._engine().connect() as conn:
            return bool(_agent_schema_present(conn))

    def session_exists(self, app_name: str, user_id: str, session_id: str) -> bool:
        with self._engine().connect() as conn:
            return bool(conn.execute(text(
                f"SELECT 1 FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND user_id = :u AND id = :s"),
                {"a": app_name, "u": user_id, "s": session_id}).scalar())

    def facts(self, keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], dict]:
        """``(app, user, session) -> {session_updated_at, event_count, first_message}`` for the sessions that exist."""
        out: dict[tuple[str, str, str], dict] = {}
        with self._engine().connect() as conn:
            for app_name, user_id, session_id in keys:
                params = {"a": app_name, "u": user_id, "s": session_id}
                updated = conn.execute(text(
                    f"SELECT update_time FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND user_id = :u AND id = :s"),
                    params).mappings().first()
                if updated is None:
                    continue
                count = conn.execute(text(
                    f"SELECT count(*) FROM {AGENT_SCHEMA}.events e WHERE e.app_name = :a AND e.user_id = :u AND e.session_id = :s "
                    "AND COALESCE((e.event_data->>'partial')::boolean, false) = false"), params).scalar()
                first = conn.execute(text(
                    "SELECT e.event_data->'content'->'parts'->0->>'text' "
                    f"FROM {AGENT_SCHEMA}.events e WHERE e.app_name = :a AND e.user_id = :u AND e.session_id = :s "
                    "AND e.event_data->>'author' = 'user' ORDER BY e.timestamp LIMIT 1"), params).scalar()
                out[(app_name, user_id, session_id)] = {"session_updated_at": updated["update_time"],
                                                        "event_count": int(count or 0), "first_message": first}
        return out

    def unlinked_count(self, linked: set[tuple[str, str, str]]) -> int:
        with self._engine().connect() as conn:
            rows = conn.execute(text(f"SELECT app_name, user_id, id FROM {AGENT_SCHEMA}.sessions")).all()
        return sum(1 for r in rows if (r[0], r[1], r[2]) not in linked)

    def owners(self, app_name: str, session_id: str) -> list[str]:
        with self._engine().connect() as conn:
            return list(conn.execute(text(f"SELECT user_id FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND id = :s"),
                                     {"a": app_name, "s": session_id}).scalars().all())

    def body(self, app_name: str, user_id: str, session_id: str) -> tuple[dict | None, list[dict]]:
        """``(session row with create_time/update_time or None, events ordered)`` of one conversation."""
        with self._engine().connect() as conn:
            session = conn.execute(text(
                f"SELECT create_time, update_time FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND user_id = :u AND id = :s"),
                {"a": app_name, "u": user_id, "s": session_id}).mappings().first()
            return (dict(session) if session else None), _events(conn, app_name, user_id, session_id)


class AdkSessionSource:
    """The one seam through which mathbank-rest reads ADK sessions: the store chosen by ``AGENT_SESSIONS_STORE``
    (``agent_sessions`` schema on PostgreSQL, ``mb-agent-sessions`` on DynamoDB). Tests replace ``adk_sessions`` wholesale."""

    @staticmethod
    def _store():
        from mathbank_rest import stores

        return stores.get_store("agent_sessions")

    def available(self) -> bool:
        return self._store().get_availability()

    def session_exists(self, app_name: str, user_id: str, session_id: str) -> bool:
        return self._store().exists_session(app_name, user_id, session_id)

    def facts(self, keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], dict]:
        """``(app, user, session) -> {session_updated_at, event_count, first_message}`` for the sessions that exist."""
        return self._store().get_session_facts(keys)

    def unlinked_count(self, linked: set[tuple[str, str, str]]) -> int:
        return self._store().count_unlinked(linked)

    def owners(self, app_name: str, session_id: str) -> list[str]:
        return self._store().list_session_owners(app_name, session_id)

    def body(self, app_name: str, user_id: str, session_id: str) -> tuple[dict | None, list[dict]]:
        """``(session row with create_time/update_time or None, events ordered)`` of one conversation."""
        return self._store().read_session_body(app_name, user_id, session_id)


adk_sessions = AdkSessionSource()


def _truncate(value: Any) -> str:
    raw = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return raw if len(raw) <= TOOL_PAYLOAD_LIMIT else raw[:TOOL_PAYLOAD_LIMIT] + "…"


def build_transcript(events: list[dict], *, include_tools: bool) -> list[dict]:
    """Turn ADK event dumps (ordered) into transcript messages.

    Streaming ``partial`` chunks are dropped (the final event repeats the full text). Students see
    only their own text and the tutor's visible replies; admins also get thinking, tool calls and
    (truncated) tool results.
    """
    messages: list[dict] = []
    for ev in events:
        data = ev.get("event_data") or {}
        if data.get("partial"):
            continue
        author = data.get("author") or "unknown"
        role = "student" if author == "user" else "tutor"
        ts = ev.get("timestamp")
        parts = ((data.get("content") or {}).get("parts")) or []
        for part in parts:
            if part.get("text") is not None:
                if part.get("thought"):
                    if include_tools:
                        messages.append({"role": role, "kind": "thinking", "text": part["text"], "author": author, "timestamp": ts})
                    continue
                idle = TUTOR_IDLE_EVENT.fullmatch(part["text"].strip()) if author == "user" else None
                if idle:
                    if include_tools:
                        messages.append({
                            "role": "system", "kind": "text",
                            "text": f"Active thinking window elapsed: {idle.group(2)}.",
                            "author": "tutor_pacing", "timestamp": ts,
                        })
                    continue
                if part["text"].strip():
                    messages.append({"role": role, "kind": "text", "text": part["text"], "author": author, "timestamp": ts})
            elif include_tools and part.get("function_call"):
                fc = part["function_call"]
                messages.append({"role": role, "kind": "tool_call", "tool": fc.get("name"),
                                 "text": _truncate(fc.get("args") or {}), "author": author, "timestamp": ts})
            elif include_tools and part.get("function_response"):
                fr = part["function_response"]
                messages.append({"role": role, "kind": "tool_result", "tool": fr.get("name"),
                                 "text": _truncate(fr.get("response") or {}), "author": author, "timestamp": ts})
        if include_tools and data.get("error_message"):
            messages.append({"role": "system", "kind": "error", "text": str(data["error_message"])[:500],
                             "author": author, "timestamp": ts})
    return messages


def register_link(conn, student_id: UUID, session_id: str, *, app_name: str = DEFAULT_APP_NAME,
                  surface: str = "HOME_CHAT", context: dict | None = None) -> dict:
    """Idempotently link an agent session to the student who owns it.

    The ADK session row must already exist with ``user_id = student_id`` — a student can never claim
    a session created under another identity (or an anonymous one).
    """
    if surface not in SURFACES:
        raise TranscriptError(f"surface must be one of {SURFACES}")
    if not _agent_schema_present(conn):
        raise NotFound("agent session store is not initialised")
    owner = str(student_id)
    exists = conn.execute(text(
        f"SELECT 1 FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND user_id = :u AND id = :s"),
        {"a": app_name, "u": owner, "s": session_id}).scalar()
    if not exists:
        raise NotFound("agent session not found for this student")
    row = conn.execute(text(
        "INSERT INTO learner.agent_session_link (agent_app_name, agent_user_id, agent_session_id, student_id, surface, context) "
        "VALUES (:a, :u, :s, :sid, :surface, CAST(:ctx AS jsonb)) "
        "ON CONFLICT (agent_app_name, agent_session_id) DO UPDATE SET last_seen_at = now(), "
        "  context = learner.agent_session_link.context || EXCLUDED.context "
        "  WHERE learner.agent_session_link.student_id = EXCLUDED.student_id "
        "RETURNING agent_session_link_id::text, (xmax = 0) AS created"),
        {"a": app_name, "u": owner, "s": session_id, "sid": owner, "surface": surface,
         "ctx": json.dumps(context or {})}).mappings().first()
    if row is None:
        raise Conflict("agent session is linked to another student")
    return {"agent_session_link_id": row["agent_session_link_id"], "created": bool(row["created"]),
            "agent_session_id": session_id, "agent_app_name": app_name, "surface": surface}


_LIST_SQL = (
    "SELECT l.agent_session_link_id::text, l.agent_app_name, l.agent_session_id, l.agent_user_id, "
    "       l.student_id::text, sp.email, l.surface, l.context, l.created_at, l.last_seen_at, "
    "       s.update_time AS session_updated_at, "
    "       (SELECT count(*) FROM {schema}.events e WHERE e.app_name = l.agent_app_name AND e.user_id = l.agent_user_id "
    "          AND e.session_id = l.agent_session_id AND COALESCE((e.event_data->>'partial')::boolean, false) = false) AS event_count, "
    "       (SELECT e.event_data->'content'->'parts'->0->>'text' FROM {schema}.events e WHERE e.app_name = l.agent_app_name "
    "          AND e.user_id = l.agent_user_id AND e.session_id = l.agent_session_id AND e.event_data->>'author' = 'user' "
    "          ORDER BY e.timestamp LIMIT 1) AS first_message "
    "  FROM learner.agent_session_link l JOIN learner.student_profile sp ON sp.student_id = l.student_id "
    "  LEFT JOIN {schema}.sessions s ON s.app_name = l.agent_app_name AND s.user_id = l.agent_user_id AND s.id = l.agent_session_id "
)


def _shape(row) -> dict:
    out = dict(row)
    first = out.pop("first_message", None)
    out["preview"] = (first or "")[:160]
    for k in ("created_at", "last_seen_at", "session_updated_at"):
        if out.get(k) is not None:
            out[k] = _iso_utc(out[k])
    out["session_missing"] = out.get("session_updated_at") is None
    return out


def list_student_sessions(conn, student_id: UUID, limit: int = 50) -> list[dict]:
    if not _agent_schema_present(conn):
        return []
    rows = conn.execute(text(_LIST_SQL.format(schema=AGENT_SCHEMA) +
                             "WHERE l.student_id = :sid ORDER BY COALESCE(s.update_time, l.last_seen_at) DESC LIMIT :lim"),
                        {"sid": str(student_id), "lim": limit}).mappings().all()
    return [_shape(r) for r in rows]


def list_all_sessions(conn, student: str | None = None, limit: int = 100) -> dict:
    if not _agent_schema_present(conn):
        return {"linked": [], "unlinked_count": 0}
    where, params = "", {"lim": limit}
    if student:
        where = "WHERE (l.student_id::text = :who OR sp.email ILIKE '%' || :who || '%') "
        params["who"] = student
    rows = conn.execute(text(_LIST_SQL.format(schema=AGENT_SCHEMA) + where +
                             "ORDER BY COALESCE(s.update_time, l.last_seen_at) DESC LIMIT :lim"), params).mappings().all()
    unlinked = conn.execute(text(
        f"SELECT count(*) FROM {AGENT_SCHEMA}.sessions s WHERE NOT EXISTS (SELECT 1 FROM learner.agent_session_link l "
        "WHERE l.agent_app_name = s.app_name AND l.agent_session_id = s.id AND l.agent_user_id = s.user_id)")).scalar()
    return {"linked": [_shape(r) for r in rows], "unlinked_count": int(unlinked or 0)}


def _events(conn, app_name: str, user_id: str, session_id: str) -> list[dict]:
    rows = conn.execute(text(
        f"SELECT timestamp, event_data FROM {AGENT_SCHEMA}.events "
        "WHERE app_name = :a AND user_id = :u AND session_id = :s ORDER BY timestamp, id"),
        {"a": app_name, "u": user_id, "s": session_id}).mappings().all()
    out = []
    for r in rows:
        data = r["event_data"]
        if isinstance(data, str):
            data = json.loads(data)
        out.append({"timestamp": _iso_utc(r["timestamp"]), "event_data": data})
    return out


def _pg_link(conn, app_name: str, session_id: str) -> dict | None:
    row = conn.execute(text(
        "SELECT l.agent_user_id, l.student_id::text, sp.email, l.surface, l.context, l.created_at "
        "FROM learner.agent_session_link l JOIN learner.student_profile sp ON sp.student_id = l.student_id "
        "WHERE l.agent_app_name = :a AND l.agent_session_id = :s"), {"a": app_name, "s": session_id}).mappings().first()
    return dict(row) if row else None


def _owner_user(link: dict | None, student_id: UUID | None, owners) -> str:
    """The ADK ``user_id`` of a conversation: through the student's own link, any link (admin), or the unique session owner."""
    if student_id is not None:
        if link is None or link["student_id"] != str(student_id):
            raise NotFound("conversation not found")
        return link["agent_user_id"]
    if link is not None:
        return link["agent_user_id"]
    found = owners()
    if not found:
        raise NotFound("conversation not found")
    if len(found) > 1:
        raise TranscriptError("session id is ambiguous across agent users")
    return found[0]


def _result(link: dict | None, user_id: str, session: dict | None, events: list[dict], session_id: str, app_name: str,
            include_tools: bool) -> dict:
    messages = build_transcript(events, include_tools=include_tools)
    result = {
        "agent_session_id": session_id,
        "agent_app_name": app_name,
        "student_id": link["student_id"] if link else None,
        "surface": link["surface"] if link else None,
        "context": link["context"] if link else {},
        "created_at": _iso_utc(session["create_time"]) if session else None,
        "updated_at": _iso_utc(session["update_time"]) if session else None,
        "messages": messages,
    }
    if include_tools:
        result["email"] = link["email"] if link else None
        result["agent_user_id"] = user_id
        result["linked"] = link is not None
    return result


def transcript(conn, session_id: str, *, student_id: UUID | None, include_tools: bool,
               app_name: str = DEFAULT_APP_NAME) -> dict:
    """Rebuild one conversation. ``student_id`` set → must be that student's linked session."""
    if not _agent_schema_present(conn):
        raise NotFound("agent session store is not initialised")
    link = _pg_link(conn, app_name, session_id)
    user_id = _owner_user(link, student_id, lambda: conn.execute(
        text(f"SELECT user_id FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND id = :s"),
        {"a": app_name, "s": session_id}).scalars().all())
    session = conn.execute(text(
        f"SELECT create_time, update_time FROM {AGENT_SCHEMA}.sessions WHERE app_name = :a AND user_id = :u AND id = :s"),
        {"a": app_name, "u": user_id, "s": session_id}).mappings().first()
    return _result(link, user_id, session, _events(conn, app_name, user_id, session_id), session_id, app_name, include_tools)


def read_transcript(session_id: str, *, student_id: UUID | None, include_tools: bool, app_name: str = DEFAULT_APP_NAME) -> dict:
    """``transcript`` with the ownership link read from the learner store and the body from the ADK seam (the body moves in WP9)."""
    from mathbank_rest import stores

    if not adk_sessions.available():
        raise NotFound("agent session store is not initialised")
    link = stores.get_store("learner").get_agent_link(app_name, session_id)
    user_id = _owner_user(link, student_id, lambda: adk_sessions.owners(app_name, session_id))
    session, events = adk_sessions.body(app_name, user_id, session_id)
    return _result(link, user_id, session, events, session_id, app_name, include_tools)
