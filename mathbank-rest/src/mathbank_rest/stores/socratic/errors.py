"""Studio errors raised inside a DynamoDB transaction plan: a ``ConditionFailed`` that remembers the staff-error it stands for.

``ddb.transact`` raises the failing op's ``conflict`` object; the store converts it to the Studio's HTTP error (``socratic_auth.fail``)
only at the boundary, so an unused conflict never logs a rejection."""
from __future__ import annotations

from fastapi import HTTPException

from mathbank_rest.socratic_auth import fail
from mathbank_rest.stores.errors import ConditionFailed


class SocraticConflict(ConditionFailed):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message, code=code)
        self.status, self.studio_code, self.studio_message = status, code, message

    def http(self) -> HTTPException:
        return fail(self.status, self.studio_code, self.studio_message)


class ReplayRace(ConditionFailed):
    """The idempotency receipt was written by a concurrent identical request: re-read it and replay."""
