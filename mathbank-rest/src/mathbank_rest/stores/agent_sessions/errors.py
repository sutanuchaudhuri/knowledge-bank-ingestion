"""Domain errors of the agent-session store (no heavy imports: the learner link store catches them)."""
from __future__ import annotations

from mathbank_rest.stores.errors import ConditionFailed, NotFound


class SessionNotFound(NotFound):
    code = "session_not_found"


class SessionAlreadyExists(ConditionFailed):
    code = "session_already_exists"


class StaleSession(ConditionFailed):
    """The session object is older than the stored one (another writer appended first) or the event id repeats."""

    code = "stale_session"


class SessionLinkedElsewhere(ConditionFailed):
    code = "session_linked_to_another_student"
