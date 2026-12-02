"""``audit`` store, PostgreSQL backend: ``audit.action_log`` (the SQL previously inlined in ``socratic_users``).

Same record shape as the DynamoDB store. ``record_audit(entry, conn=conn)`` joins the caller's transaction, which is how every
authoring-plane mutation keeps its audit row atomic. ``actor_auth`` and ``on_behalf_of`` have no column: they are folded into
``after_state`` only when set.
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from mathbank_rest.db.postgres import engine
from mathbank_rest.stores import ddb
from mathbank_rest.stores.audit.protocol import MAX_LIMIT, AuditEntry
from mathbank_rest.stores.errors import StoreNotImplemented

_COLUMNS = "action_log_id::text AS audit_id, actor_type, actor_id, action, entity_type, entity_id, before_state, after_state, request_id, created_at"


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True, default=str)


def _row(row: Any) -> dict:
    out = dict(row)
    created = out["created_at"]
    out["created_at"] = created.isoformat() if hasattr(created, "isoformat") else created
    return {**out, "actor_auth": None, "on_behalf_of": None}


class PostgresAuditStore:
    backend = "postgres"

    def audit_op(self, entry: AuditEntry) -> Any:
        raise StoreNotImplemented("audit_op is DynamoDB only; on PostgreSQL pass conn= to record_audit", context="audit", backend="postgres")

    def record_audit(self, entry: AuditEntry, *, conn: Any = None) -> str:
        entry = entry.normalised()
        after = entry.after_state
        extras = {k: v for k, v in (("actor_auth", entry.actor_auth), ("on_behalf_of", entry.on_behalf_of)) if v}
        if extras:
            after = {**(after if isinstance(after, dict) else {"value": after}), **extras}
        params = {"actor_type": entry.actor_type, "actor_id": entry.actor_id, "action": entry.action, "entity": entry.entity_type,
                  "entity_id": entry.entity_id, "before": _json(entry.before_state), "after": _json(after), "request_id": entry.request_id}
        sql = text("""
            INSERT INTO audit.action_log(actor_type, actor_id, action, entity_type, entity_id, before_state, after_state, request_id)
            VALUES (:actor_type, :actor_id, :action, :entity, :entity_id, CAST(:before AS jsonb), CAST(:after AS jsonb), :request_id)
            RETURNING action_log_id::text
        """)
        if conn is not None:
            return conn.execute(sql, params).scalar_one()
        with engine.begin() as own:
            own.execute(text("SET LOCAL statement_timeout = '3s'"))
            return own.execute(sql, params).scalar_one()

    def list_audit(self, *, entity_type: str | None = None, entity_id: str | None = None, actor_type: str | None = None,
                   actor_id: str | None = None, request_id: str | None = None, action: str | None = None,
                   since: Any = None, until: Any = None, limit: int = 50, next_token: str | None = None) -> dict:
        limit = max(1, min(int(limit), MAX_LIMIT))
        offset = int(ddb.verify_token(next_token, t="audit.action_log")["o"]) if next_token else 0
        where, params = [], {"limit": limit + 1, "offset": offset}
        for column, value in (("entity_type", entity_type.strip().upper() if entity_type else None), ("entity_id", entity_id),
                              ("actor_type", actor_type), ("actor_id", actor_id), ("request_id", request_id), ("action", action)):
            if value is not None:
                where.append(f"{column} = :{column}")
                params[column] = value
        if since is not None:
            where.append("created_at >= :since")
            params["since"] = since
        if until is not None:
            where.append("created_at < :until")
            params["until"] = until
        sql = text(f"SELECT {_COLUMNS} FROM audit.action_log {'WHERE ' + ' AND '.join(where) if where else ''} "
                   "ORDER BY created_at DESC, action_log_id DESC LIMIT :limit OFFSET :offset")
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL statement_timeout = '5s'"))
            rows = conn.execute(sql, params).mappings().all()
        token = ddb.sign_token({"t": "audit.action_log", "o": offset + limit}) if len(rows) > limit else None
        return {"items": [_row(r) for r in rows[:limit]], "next_token": token}

    def get_audit(self, audit_id: str) -> dict | None:
        with engine.begin() as conn:
            row = conn.execute(text(f"SELECT {_COLUMNS} FROM audit.action_log WHERE action_log_id::text = :id"),
                               {"id": audit_id}).mappings().first()
        return None if row is None else _row(row)
