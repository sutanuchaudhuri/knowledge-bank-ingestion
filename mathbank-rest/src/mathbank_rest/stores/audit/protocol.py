"""Audit store contract (requirement 70 C5 W-AU1/W-AU2, requirement 71 WP9), flag ``AUDIT_STORE=postgres|dynamodb|frozen``.

``AuditEntry`` is one staff/admin/system mutation. Two ways to write it:

* ``record_audit(entry)``  its own write (Studio access audit, best effort);
* ``audit_op(entry)``      DynamoDB only: the ``mb-audit`` Put to append to the mutation's own ``TransactWriteItems`` (unit of
                           work), so a change and its audit row commit or fail together. On PostgreSQL the mutation passes
                           its connection: ``record_audit(entry, conn=conn)``.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Protocol

from mathbank_rest.stores.errors import ValidationFailed

ACTOR_TYPES = ("STUDENT", "ADMIN", "AI", "SYSTEM")
ENTITY_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
RETENTION_DAYS = 400
MAX_LIMIT = 200


@dataclasses.dataclass(frozen=True)
class AuditEntry:
    actor_type: str
    actor_id: str | None
    action: str
    entity_type: str
    entity_id: str
    before_state: Any = None
    after_state: Any = None
    request_id: str | None = None
    actor_auth: str | None = None       # cognito | admin_key | jwt | system
    on_behalf_of: str | None = None

    def normalised(self) -> AuditEntry:
        """Upper-cased entity type (AUD-S03: legacy writers used lower-case theorem names) and a validated vocabulary."""
        entity_type = self.entity_type.strip().upper()
        if not ENTITY_TYPE_RE.match(entity_type):
            raise ValidationFailed("entity_type must match ^[A-Z][A-Z0-9_]*$", entity_type=self.entity_type)
        if self.actor_type not in ACTOR_TYPES:
            raise ValidationFailed(f"actor_type must be one of {ACTOR_TYPES}", actor_type=self.actor_type)
        if not self.action.strip() or not str(self.entity_id):
            raise ValidationFailed("action and entity_id are required")
        return dataclasses.replace(self, entity_type=entity_type, entity_id=str(self.entity_id))


class AuditStore(Protocol):
    backend: str

    def record_audit(self, entry: AuditEntry, *, conn: Any = None) -> str:
        """Append one record and return its id. PostgreSQL: on ``conn`` when given (same transaction), else its own."""

    def audit_op(self, entry: AuditEntry) -> Any:
        """DynamoDB only: the ``ddb.TxOp`` that writes the record, for the caller's own transaction."""

    def list_audit(self, *, entity_type: str | None = None, entity_id: str | None = None, actor_type: str | None = None,
                   actor_id: str | None = None, request_id: str | None = None, action: str | None = None,
                   since: Any = None, until: Any = None, limit: int = 50, next_token: str | None = None) -> dict:
        """``{"items": [record, ...], "next_token": str | None}`` newest first. DynamoDB needs an entity, an actor or a request id."""

    def get_audit(self, audit_id: str) -> dict | None:
        """One record by id."""
