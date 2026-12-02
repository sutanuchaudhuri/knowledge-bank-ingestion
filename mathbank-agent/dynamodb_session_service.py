"""ADK ``SessionService`` on DynamoDB (requirement 71 WP9, design C5).

``DatabaseSessionService`` (PostgreSQL, schema ``agent_sessions``) stays the default; ``AGENT_SESSIONS_STORE=dynamodb`` selects
this service (see ``session_config.create_agent_session_service``). It owns no persistence logic: it translates ADK ``Session`` /
``Event`` objects to the JSON operations of mathbank-rest's ``DynamoDBAgentSessionsStore`` (``mb-agent-sessions``) and back, so the
agent and the REST transcript reads share one store, one key layout and one set of rules:

* optimistic concurrency by ``Session._storage_update_marker`` (``v<version>`` of the SESSION item) -> ``StaleSessionError``;
* ``app:`` / ``user:`` state in their own items and merged into every session on read, ``temp:`` state never persisted;
* events ordered by (timestamp, id); a partial event is never stored.

ADK is pinned to the 2.11 line in ``pyproject.toml`` because this module relies on two of its private helpers
(``_session_util.extract_json_safe_state_delta`` and ``errors._stale_session_error``).
"""
from __future__ import annotations

import asyncio
import copy
from typing import Any

from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.errors.session_not_found_error import SessionNotFoundError
from google.adk.events.event import Event
from google.adk.platform import time as platform_time
from google.adk.platform import uuid as platform_uuid
from google.adk.sessions import _session_util
from google.adk.sessions.base_session_service import (
    BaseSessionService,
    GetSessionConfig,
    ListSessionsResponse,
)
from google.adk.sessions.session import Session
from google.adk.sessions.state import State
from typing_extensions import override

STALE_MESSAGE = (
    "The session has been modified in storage since it was loaded. Please reload the session before appending more events."
)


def merge_state(app_state: dict[str, Any], user_state: dict[str, Any], session_state: dict[str, Any]) -> dict[str, Any]:
    """The session state as ADK serves it: session keys plus ``app:`` and ``user:`` prefixed keys."""
    merged = copy.deepcopy(session_state)
    merged.update({State.APP_PREFIX + k: v for k, v in app_state.items()})
    merged.update({State.USER_PREFIX + k: v for k, v in user_state.items()})
    return merged


def default_store():
    """The REST store, imported lazily: the agent needs mathbank-rest installed only when this service is selected."""
    from mathbank_rest.stores.agent_sessions.dynamodb import DynamoDBAgentSessionsStore

    return DynamoDBAgentSessionsStore()


class DynamoDBSessionService(BaseSessionService):
    def __init__(self, store: Any | None = None) -> None:
        self._store = store if store is not None else default_store()

    @staticmethod
    def _session(data: dict, *, app_state: dict, user_state: dict, events: list[Event] | None = None) -> Session:
        session = Session(id=data["id"], app_name=data["app_name"], user_id=data["user_id"],
                          state=merge_state(app_state, user_state, data["state"]), events=events or [],
                          last_update_time=data["update_time"])
        session._storage_update_marker = data["marker"]
        return session

    @override
    async def create_session(self, *, app_name: str, user_id: str, state: dict[str, Any] | None = None,
                             session_id: str | None = None) -> Session:
        session_id = session_id or platform_uuid.new_uuid()
        deltas = _session_util.extract_json_safe_state_delta(state or {})
        errors = _store_errors()
        try:
            made = await asyncio.to_thread(self._store.create_session, app_name, user_id, session_id, state=deltas["session"],
                                           app_delta=deltas["app"], user_delta=deltas["user"], now=platform_time.get_time())
        except errors.SessionAlreadyExists:
            raise AlreadyExistsError(f"Session with id {session_id} already exists.") from None
        return self._session(made, app_state=made["app_state"], user_state=made["user_state"])

    @override
    async def get_session(self, *, app_name: str, user_id: str, session_id: str,
                          config: GetSessionConfig | None = None) -> Session | None:
        data = await asyncio.to_thread(
            self._store.get_session, app_name, user_id, session_id,
            num_recent_events=config.num_recent_events if config else None,
            after_timestamp=(config.after_timestamp or None) if config else None)
        if data is None:
            return None
        events = [Event.model_validate(e) for e in data["events"]]
        return self._session(data, app_state=data["app_state"], user_state=data["user_state"], events=events)

    @override
    async def list_sessions(self, *, app_name: str, user_id: str | None = None) -> ListSessionsResponse:
        listed = await asyncio.to_thread(self._store.list_sessions, app_name, user_id)
        return ListSessionsResponse(sessions=[
            self._session(s, app_state=listed["app_state"], user_state=listed["user_states"].get(s["user_id"], {}))
            for s in listed["sessions"]])

    @override
    async def delete_session(self, *, app_name: str, user_id: str, session_id: str) -> None:
        await asyncio.to_thread(self._store.delete_session, app_name, user_id, session_id)

    @override
    async def get_user_state(self, *, app_name: str, user_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._store.get_user_state, app_name, user_id)

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        if event.partial:
            return event
        self._apply_temp_state(session, event)      # visible to later agents of this invocation, never persisted
        event = self._trim_temp_delta_state(event)
        deltas = _session_util.extract_json_safe_state_delta(event.actions.state_delta if event.actions.state_delta else {})
        errors = _store_errors()
        try:
            stored = await asyncio.to_thread(
                self._store.append_event, session.app_name, session.user_id, session.id,
                event=event.model_dump(exclude_none=True, mode="json"), expected_marker=session._storage_update_marker,
                last_update_time=session.last_update_time, last_event_id=session.events[-1].id if session.events else None,
                session_delta=deltas["session"], app_delta=deltas["app"], user_delta=deltas["user"])
        except errors.SessionNotFound:
            raise SessionNotFoundError(f"Session {session.id} not found.") from None
        except errors.StaleSession:
            raise StaleSessionError(STALE_MESSAGE) from None
        session.last_update_time = stored["update_time"]
        session._storage_update_marker = stored["marker"]
        return self._commit_event_to_session(session, event)

    async def close(self) -> None:
        """Nothing to dispose: boto3 clients are shared and process-wide."""


def _store_errors():
    from mathbank_rest.stores.agent_sessions import errors

    return errors
