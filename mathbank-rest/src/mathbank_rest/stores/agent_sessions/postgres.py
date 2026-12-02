"""``agent_sessions`` store, PostgreSQL backend: the link seam over the ADK ``agent_sessions`` schema, delegating to
``agent_transcripts.PostgresAdkSessions`` (the SQL that used to be inlined behind ``adk_sessions``). The ADK operations are not
served here: on PostgreSQL the agent keeps ADK's own ``DatabaseSessionService``."""
from __future__ import annotations

from typing import Any

from mathbank_rest.stores.errors import StoreNotImplemented


def _adk_only_on_dynamodb(what: str) -> StoreNotImplemented:
    return StoreNotImplemented(f"{what}: on PostgreSQL the agent uses ADK's DatabaseSessionService", context="agent_sessions",
                               backend="postgres")


class PostgresAgentSessionsStore:
    backend = "postgres"

    @staticmethod
    def _source():
        from mathbank_rest import agent_transcripts

        return agent_transcripts.PostgresAdkSessions()

    def get_availability(self) -> bool:
        return self._source().available()

    def exists_session(self, app_name: str, user_id: str, session_id: str) -> bool:
        return self._source().session_exists(app_name, user_id, session_id)

    def get_session_facts(self, keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], dict]:
        return self._source().facts(keys)

    def count_unlinked(self, linked: set[tuple[str, str, str]]) -> int:
        return self._source().unlinked_count(linked)

    def list_session_owners(self, app_name: str, session_id: str) -> list[str]:
        return self._source().owners(app_name, session_id)

    def read_session_body(self, app_name: str, user_id: str, session_id: str) -> tuple[dict | None, list[dict]]:
        return self._source().body(app_name, user_id, session_id)

    def create_session(self, *_a: Any, **_k: Any):
        raise _adk_only_on_dynamodb("create_session")

    def get_session(self, *_a: Any, **_k: Any):
        raise _adk_only_on_dynamodb("get_session")

    def list_sessions(self, *_a: Any, **_k: Any):
        raise _adk_only_on_dynamodb("list_sessions")

    def get_user_state(self, *_a: Any, **_k: Any):
        raise _adk_only_on_dynamodb("get_user_state")

    def append_event(self, *_a: Any, **_k: Any):
        raise _adk_only_on_dynamodb("append_event")

    def delete_session(self, *_a: Any, **_k: Any):
        raise _adk_only_on_dynamodb("delete_session")
