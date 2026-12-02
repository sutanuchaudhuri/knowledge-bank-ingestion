"""Write models of ``mb-agent-sessions`` for the ADK session service (requirement 71 WP9, design C5).

Unregistered widenings of the generated models, which describe the migrated rows exactly: ADK timestamps are plain floats (an
integral epoch decodes from DynamoDB as an int, which ``StrictFloat`` rejects), event ids are not always UUIDs, and the state
items carry the optimistic ``version``. Every migrated item still parses.
"""
from __future__ import annotations

from typing import ClassVar

from pydantic import Field, StrictStr

from mathbank_rest.models.base import DdbItem
from mathbank_rest.models.ddb.agent_sessions import (
    AgentSessionsAppState,
    AgentSessionsEvent,
    AgentSessionsSession,
    AgentSessionsUserState,
)


class SessionItem(AgentSessionsSession):
    create_time: float
    update_time: float


class EventItem(AgentSessionsEvent):
    SK: str = Field(pattern=r"^EVT#\d{17}#.+$")
    event_id: StrictStr
    timestamp: float


class AppStateItem(AgentSessionsAppState):
    update_time: float


class UserStateItem(AgentSessionsUserState):
    update_time: float


class SessionIndexRow(DdbItem):
    """A session as projected into GSI1 (INCLUDE) or GSI2 (KEYS_ONLY): the keys, which resolve to a ``SessionItem``; ``GSI2SK`` is
    ``USER#<user_id>`` on the session-id index."""

    CTX: ClassVar[str] = "agent_sessions"    # unregistered model: typed.query needs the context
    type: str = "SESSION"
