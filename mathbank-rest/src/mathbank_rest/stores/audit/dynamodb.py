"""``audit`` store on DynamoDB (``mb-audit``), requirement 70 C5 and requirement 71 WP9.

One item per record: ``ENTITY#<TYPE>#<id>`` / ``AT#<µs:017>#<audit_id>``, with GSI1 ``ACTOR#<type>#<id>`` (what did this admin do,
AUD-S04), sparse GSI2 ``REQ#<request_id>`` and KEYS_ONLY GSI3 ``AUDIT#<audit_id>``. ``audit_op`` returns the Put that a mutation
adds to its own transaction; the table is append-only (runtime IAM has no Update/Delete, the tamper stream consumer alarms).
Reads need a partition: an entity, an actor or a request id. Reporting by action or date alone belongs to Athena, not to this store.
"""
from __future__ import annotations

import datetime as dt
import time
from typing import Any

from mathbank_rest.models.manual.audit import AuditKeyRow, RuntimeAudit
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.audit.protocol import MAX_LIMIT, RETENTION_DAYS, AuditEntry
from mathbank_rest.stores.errors import ConditionFailed, ValidationFailed

_PAGES = 10  # pages read at most when an `action` filter thins a page out


def _micros(value: Any) -> int:
    if isinstance(value, dt.datetime):
        return int((value if value.tzinfo else value.replace(tzinfo=dt.UTC)).timestamp() * 1_000_000)
    return int(dt.datetime.fromisoformat(str(value)).timestamp() * 1_000_000)


def _at(micros: int, audit_id: str = "") -> str:
    return f"AT#{micros:017d}#{audit_id}"


def build_item(entry: AuditEntry) -> RuntimeAudit:
    entry = entry.normalised()
    audit_id, now = ddb.uuid7(), int(time.time() * 1_000_000)
    at = _at(now, audit_id)
    actor_id = entry.actor_id or "anonymous"
    return RuntimeAudit(
        PK=f"ENTITY#{entry.entity_type}#{entry.entity_id}", SK=at, GSI1PK=f"ACTOR#{entry.actor_type}#{actor_id}", GSI1SK=at,
        GSI2PK=f"REQ#{entry.request_id}" if entry.request_id else None, GSI2SK=at if entry.request_id else None,
        GSI3PK=f"AUDIT#{audit_id}", GSI3SK="AUDIT", audit_id=audit_id, actor_type=entry.actor_type, actor_id=actor_id,
        action=entry.action, entity_type=entry.entity_type, entity_id=entry.entity_id, before_state=entry.before_state,
        after_state=entry.after_state, request_id=entry.request_id, actor_auth=entry.actor_auth, on_behalf_of=entry.on_behalf_of,
        source_table="mb-audit", created_at=ddb.now_iso(), ttl=ddb.epoch_after(RETENTION_DAYS))


def audit_put(entry: AuditEntry) -> ddb.TxOp:
    """The ``mb-audit`` Put (``attribute_not_exists(PK)``) of one mutation, for the context's own ``ddb.transact``."""
    return typed.tx_put(build_item(entry), ddb.NOT_EXISTS, ConditionFailed("audit record already exists"), "audit")


def record(item: RuntimeAudit) -> dict:
    return {"audit_id": str(item.audit_id), "actor_type": item.actor_type, "actor_id": item.actor_id, "action": item.action,
            "entity_type": item.entity_type, "entity_id": item.entity_id, "before_state": item.resolve("before_state"),
            "after_state": item.resolve("after_state"), "request_id": item.request_id, "actor_auth": item.actor_auth,
            "on_behalf_of": item.on_behalf_of, "created_at": ddb.encode(item.created_at)}


class DynamoDBAuditStore:
    backend = "dynamodb"

    def audit_op(self, entry: AuditEntry) -> ddb.TxOp:
        return audit_put(entry)

    def record_audit(self, entry: AuditEntry, *, conn: Any = None) -> str:
        op = audit_put(entry)
        ddb.transact([op])
        return op.item["audit_id"]

    def list_audit(self, *, entity_type: str | None = None, entity_id: str | None = None, actor_type: str | None = None,
                   actor_id: str | None = None, request_id: str | None = None, action: str | None = None,
                   since: Any = None, until: Any = None, limit: int = 50, next_token: str | None = None) -> dict:
        limit = max(1, min(int(limit), MAX_LIMIT))
        if entity_type and entity_id is not None:
            pk, index = f"ENTITY#{entity_type.strip().upper()}#{entity_id}", None
        elif actor_type and actor_id:
            pk, index = f"ACTOR#{actor_type}#{actor_id}", "GSI1"
        elif request_id:
            pk, index = f"REQ#{request_id}", "GSI2"
        else:
            raise ValidationFailed("filter by entity (type and id), actor (type and id) or request_id")
        lo = _micros(since) if since else 0
        hi = _micros(until) if until else 10**17 - 1
        between = (_at(lo), _at(hi, "~"))
        items: list[dict] = []
        token = next_token
        for _ in range(_PAGES):
            page = typed.query(RuntimeAudit if index != "GSI2" else AuditKeyRow, pk, index=index, sk_between=between, forward=False,
                               limit=limit - len(items), next_token=token)
            token = page.next_token
            if index == "GSI2":      # KEYS_ONLY: resolve the base items, keeping the index order
                found = {(i.PK, i.SK): i for i in typed.batch_get(RuntimeAudit, [(r.PK, r.SK) for r in page.items])}
                parsed = [found[(r.PK, r.SK)] for r in page.items if (r.PK, r.SK) in found]
            else:
                parsed = page.items
            items += [record(i) for i in parsed if action is None or i.action == action]
            if token is None or len(items) >= limit:
                break
        return {"items": items, "next_token": token}

    def get_audit(self, audit_id: str) -> dict | None:
        keys = typed.query(AuditKeyRow, f"AUDIT#{audit_id}", index="GSI3", limit=1).items
        if not keys:
            return None
        item = typed.get(RuntimeAudit, keys[0].PK, keys[0].SK)
        return None if item is None else record(item)
