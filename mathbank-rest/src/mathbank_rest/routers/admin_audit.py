"""Audit reads (AUD-E01, AUD-E02): ``GET /v1/admin/audit/action-logs`` and ``.../{audit_id}``.

Behind ``AUDIT_STORE``: ``audit.action_log`` on PostgreSQL, ``mb-audit`` on DynamoDB (where a read names an entity, an actor or a
request id; reporting by action or date alone is an Athena query over the daily exports). Needs the admin identity of requirement 71
WP1a: a staff session with ``manage_users``, or the admin key (the service actor, which holds every capability). Records are
append-only: there is no write route.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from mathbank_rest import stores
from mathbank_rest.security import Actor, admin_actor

router = APIRouter(prefix="/v1/admin/audit", tags=["admin-audit"])
ManageUsers = Annotated[Actor, Depends(admin_actor("manage_users"))]


class ActionLog(BaseModel):
    audit_id: str
    actor_type: str
    actor_id: str | None = None
    action: str
    entity_type: str
    entity_id: str
    before_state: dict | list | None = None
    after_state: dict | list | None = None
    request_id: str | None = None
    created_at: str


class ActionLogPage(BaseModel):
    items: list[ActionLog]
    limit: int
    next_token: str | None = None


@router.get("/action-logs", response_model=ActionLogPage)
def list_action_logs(
    _actor: ManageUsers, entity_type: str | None = Query(None, max_length=100), entity_id: str | None = Query(None, max_length=200),
    actor_type: str | None = Query(None, max_length=20), actor_id: str | None = Query(None, max_length=200),
    request_id: str | None = Query(None, max_length=200), action: str | None = Query(None, max_length=100),
    from_: Annotated[datetime | None, Query(alias="from")] = None, to: datetime | None = None,
    limit: int = Query(50, ge=1, le=200), next_token: str | None = Query(None, max_length=4096),
) -> dict:
    """Newest first. With DynamoDB, pass (entity_type and entity_id), (actor_type and actor_id) or request_id."""
    page = stores.get_store("audit").list_audit(entity_type=entity_type, entity_id=entity_id, actor_type=actor_type, actor_id=actor_id,
                                                request_id=request_id, action=action, since=from_, until=to, limit=limit,
                                                next_token=next_token)
    return {"items": page["items"], "limit": limit, "next_token": page["next_token"]}


@router.get("/action-logs/{audit_id}", response_model=ActionLog)
def get_action_log(audit_id: str, _actor: ManageUsers) -> dict:
    record = stores.get_store("audit").get_audit(audit_id)
    if record is None:
        raise HTTPException(404, "audit record not found")
    return record
