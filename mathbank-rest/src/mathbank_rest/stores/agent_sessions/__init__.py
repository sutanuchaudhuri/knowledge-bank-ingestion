"""ADK agent-session store (requirement 71 WP9): ``AGENT_SESSIONS_STORE=postgres|dynamodb|frozen[:backend]``.

``PostgresAgentSessionsStore`` reads the framework-owned ``agent_sessions`` schema (the ADK ``DatabaseSessionService`` stays the
agent's default session service); ``DynamoDBAgentSessionsStore`` is the ``mb-agent-sessions`` store behind the agent's
``DynamoDBSessionService`` and behind mathbank-rest's transcript reads. Loaded lazily so the DynamoDB store never imports the
Postgres one.
"""
from __future__ import annotations

from typing import Any

__all__ = ["DynamoDBAgentSessionsStore", "PostgresAgentSessionsStore"]


def __getattr__(name: str) -> Any:
    if name == "PostgresAgentSessionsStore":
        from mathbank_rest.stores.agent_sessions.postgres import PostgresAgentSessionsStore

        return PostgresAgentSessionsStore
    if name == "DynamoDBAgentSessionsStore":
        from mathbank_rest.stores.agent_sessions.dynamodb import DynamoDBAgentSessionsStore

        return DynamoDBAgentSessionsStore
    raise AttributeError(name)
