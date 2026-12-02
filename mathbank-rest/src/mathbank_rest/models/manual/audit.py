"""``mb-audit`` write model of the runtime audit writer (requirement 70 C5, requirement 71 WP9).

The generated ``AuditAudit`` describes the migrated Socratic rows (UUID entity ids, ``after_state`` shaped like a draft save).
``RuntimeAudit`` widens it, unregistered like ``FeedbackAudit``, to every entity the runtime stores audit: any
``^[A-Z][A-Z0-9_]*$`` entity type, free-form entity ids (a Studio username), an optional request id, and the
``actor_auth`` / ``on_behalf_of`` attributes of the design. Keys are those of ``mathbank-db/aws/dynamo/specs/staff.py::audit``.
"""
from __future__ import annotations

from typing import Any, ClassVar

from pydantic import Field, StrictStr

from mathbank_rest.models.base import DdbItem
from mathbank_rest.models.ddb.audit import AuditAudit

ACTOR_TYPES = ("STUDENT", "ADMIN", "AI", "SYSTEM")
ACTOR_AUTHS = ("cognito", "admin_key", "jwt", "system")
ENTITY_TYPE_RE = r"^[A-Z][A-Z0-9_]*$"


class RuntimeAudit(AuditAudit):
    """Audit record written in the same transaction as the mutation it describes."""

    PK: str = Field(pattern=r"^ENTITY#[A-Z][A-Z0-9_]*#.+$")
    entity_id: StrictStr
    entity_type: StrictStr = Field(pattern=ENTITY_TYPE_RE)
    after_state: Any | None = None
    migrated_from: StrictStr | None = None
    request_id: StrictStr | None = None
    source_table: StrictStr | None = None
    actor_auth: StrictStr | None = None
    on_behalf_of: StrictStr | None = None


class AuditKeyRow(DdbItem):
    """A KEYS_ONLY index row (GSI2 request lookup, GSI3 audit-id lookup): only the base-table keys, which resolve to a ``RuntimeAudit``."""

    CTX: ClassVar[str] = "audit"             # unregistered model: typed.query needs the context
    type: str = "AUDIT"
