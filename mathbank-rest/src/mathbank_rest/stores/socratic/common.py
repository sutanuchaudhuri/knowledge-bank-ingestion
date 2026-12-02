"""Helpers shared by the DynamoDB Socratic store: keys, owner-scoped loads, the Studio error boundary and projected queries."""
from __future__ import annotations

import functools
import hashlib
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from mathbank_rest.config import settings
from mathbank_rest.models.manual.socratic import RevisionItem, WorkflowItem
from mathbank_rest.socratic_auth import StaffActor, fail
from mathbank_rest.socratic_contracts import Workflow
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.audit import AuditEntry
from mathbank_rest.stores.errors import StoreError, StoreUnavailable
from mathbank_rest.stores.socratic.errors import SocraticConflict

CTX = "socratic"
MAX_PAGE = 100
MAX_OFFSET = 1000


def wf_pk(workflow_id: Any) -> str:
    return f"WF#{workflow_id}"


def owner_pk(actor_id: str) -> str:
    return f"OWNER#{actor_id}"


def rev_sk(revision: int) -> str:
    return f"REV#{revision:010d}"


def preview_pk(preview_id: Any) -> str:
    return f"PREVIEW#{preview_id}"


def tx_token(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:36]


def audit_entry(actor: StaffActor, action: str, entity_type: str, entity_id: Any, *, key: str | None = None,
                after: dict | None = None) -> AuditEntry:
    return AuditEntry("ADMIN", actor.actor_id, action, entity_type, str(entity_id), after_state=after, request_id=key,
                      actor_auth="cognito" if settings.socratic_auth_mode == "cognito" else "system")


def storage_unavailable() -> HTTPException:
    return fail(503, "SOCRATIC_STORAGE_UNAVAILABLE", "Draft storage is unavailable; no success is assumed.")


def guarded(fn: Callable) -> Callable:
    """Studio error boundary: a plan conflict becomes its staff error, a storage failure the sanitized 503 (no AWS detail leaks)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except SocraticConflict as exc:
            raise exc.http() from None
        except (ClientError, BotoCoreError, StoreUnavailable):
            raise storage_unavailable() from None
        except StoreError as exc:
            if exc.status_code >= 500:
                raise storage_unavailable() from None
            raise

    return wrapper


def load_workflow(workflow_id: UUID, actor: StaffActor) -> WorkflowItem:
    """The owner's draft pointer; a draft of someone else is indistinguishable from a missing one."""
    wf = typed.get(WorkflowItem, wf_pk(workflow_id), "WF")
    if wf is None or wf.owner_id != actor.actor_id:
        raise fail(404, "SOCRATIC_DRAFT_NOT_FOUND", "Draft not found.")
    return wf


def load_revision(workflow_id: UUID | str, revision: int) -> RevisionItem:
    item = typed.get(RevisionItem, wf_pk(workflow_id), rev_sk(revision))
    if item is None:
        raise fail(404, "SOCRATIC_DRAFT_NOT_FOUND", "Draft not found.")
    return item


def dto(wf: WorkflowItem, rev: RevisionItem) -> Workflow:
    return Workflow.model_validate({
        "workflow_id": wf.workflow_id, "title": wf.title, "domain": wf.domain, "revision": rev.revision,
        "content_hash": rev.content_hash, "updated_at": rev.created_at, "program": rev.resolve("program")})


def query_projected(pk: str, project: list[str], *, sk_begins: str | None = None, sk_between: tuple[str, str] | None = None,
                    forward: bool = True, limit: int = 50, next_token: str | None = None, index: str | None = None) -> dict:
    """``ddb.query_page`` with a ProjectionExpression: history and listings never read private ``response`` / ``evidence`` /
    ``result`` / ``program`` attributes they do not return."""
    limit = max(1, min(int(limit), MAX_PAGE * 2))
    pk_attr, sk_attr = (f"{index}PK", f"{index}SK") if index else ("PK", "SK")
    names = {"#pk": pk_attr, **{f"#p{i}": a for i, a in enumerate(project)}}
    values: dict[str, Any] = {":pk": pk}
    cond = "#pk = :pk"
    if sk_begins is not None:
        names["#sk"], values[":sb"] = sk_attr, sk_begins
        cond += " AND begins_with(#sk, :sb)"
    elif sk_between is not None:
        names["#sk"], values[":lo"], values[":hi"] = sk_attr, *sk_between
        cond += " AND #sk BETWEEN :lo AND :hi"
    kw: dict[str, Any] = {"TableName": ddb.table_name(CTX), "KeyConditionExpression": cond, "ExpressionAttributeNames": names,
                          "ExpressionAttributeValues": ddb._ser_map(values), "Limit": limit, "ScanIndexForward": forward,
                          "ProjectionExpression": ", ".join(f"#p{i}" for i in range(len(project)))}
    if index:
        kw["IndexName"] = index
    else:
        kw["ConsistentRead"] = True
    if next_token:
        payload = ddb.verify_token(next_token, t=kw["TableName"], i=index or "", p=pk, f=forward)
        kw["ExclusiveStartKey"] = {k: {"S": v} for k, v in payload["k"].items()}
    r = ddb.client().query(**kw)
    token = None
    if r.get("LastEvaluatedKey"):
        token = ddb.sign_token({"t": kw["TableName"], "i": index or "", "p": pk, "f": forward,
                                "k": {k: v["S"] for k, v in r["LastEvaluatedKey"].items()}})
    return {"items": [ddb._des_item(x) for x in r.get("Items", [])], "next_token": token}
