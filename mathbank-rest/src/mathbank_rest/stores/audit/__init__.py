"""Audit store (requirement 71 WP9): ``AUDIT_STORE=postgres|dynamodb|frozen[:backend]``.

``PostgresAuditStore`` writes ``audit.action_log``; ``DynamoDBAuditStore`` is the ``mb-audit`` writer whose ``audit_op`` every
DynamoDB-backed context appends to its own transaction. Loaded lazily so the DynamoDB store never imports the Postgres one.
"""
from __future__ import annotations

from typing import Any

from mathbank_rest.stores.audit.protocol import AuditEntry, AuditStore

__all__ = ["AuditEntry", "AuditStore", "DynamoDBAuditStore", "PostgresAuditStore", "audit_op"]


def __getattr__(name: str) -> Any:
    if name == "PostgresAuditStore":
        from mathbank_rest.stores.audit.postgres import PostgresAuditStore

        return PostgresAuditStore
    if name == "DynamoDBAuditStore":
        from mathbank_rest.stores.audit.dynamodb import DynamoDBAuditStore

        return DynamoDBAuditStore
    raise AttributeError(name)


def audit_op(entry: AuditEntry) -> Any:
    """The ``mb-audit`` Put of one mutation for a DynamoDB context's own transaction (always DynamoDB: callers use it
    only on their DynamoDB code path, whatever ``AUDIT_STORE`` says for stand-alone records)."""
    from mathbank_rest.stores.audit.dynamodb import audit_put

    return audit_put(entry)
