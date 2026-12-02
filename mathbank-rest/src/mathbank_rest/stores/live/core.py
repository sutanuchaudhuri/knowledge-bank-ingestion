"""Shared machinery of the DynamoDB live store: key builders, item loading, and the one commit path every session
mutation uses (design C3 §4.2).

A command is *load -> authorise -> pure transition -> commit*. The commit is a single ``TransactWriteItems`` that
always contains a compare-and-set on the session's ``SEQ`` item (``last_sequence``): commit order is sequence order and
sequences are gap-free. A transaction that loses a race on ``SEQ`` / ``META`` is re-read and re-dispatched (bounded,
jittered), never surfaced as a 500; exhaustion is ``503 LIVE_CONTENTION`` and nothing was written, so the client retries
with the same ``client_command_id``.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import os
import random
import time
from collections.abc import Callable, Iterable
from typing import Any, TypeVar
from uuid import uuid4

from mathbank_rest import live_runtime as lr
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.base import DdbItem
from mathbank_rest.models.ddb.live import LiveEvt
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import (
    ConditionFailed,
    RevisionConflict,
    StoreError,
    StoreUnavailable,
)

CTX = "live"
MAX_ATTEMPTS = 8
SERVICE_ACTOR = "instructor:admin"            # the shared admin key with no X-Actor-Id: the ops / service identity
GATEWAY_ACTOR = f"instructor:{os.environ.get('LIVE_GATEWAY_ACTOR', 'live-gateway')}"   # mathbank-live's system actor (event pump)
ID_PATTERN_ERROR = "ids used in keys cannot contain '#'"
M_ITEM = TypeVar("M_ITEM", bound=DdbItem)

EXTRA_STAFF_COMMANDS = {"CANCEL", "SET_PARTICIPANT_GROUP", "REMOVE_PARTICIPANT"}
STAFF_COMMANDS = lr.CONTROL_COMMANDS | EXTRA_STAFF_COMMANDS
OPEN_STATUSES = ("ACTIVE", "PAUSED")


class Retry(Exception):
    """A compare-and-set lost a race: re-read and re-dispatch."""


RETRYABLE = (Retry, ConditionFailed, RevisionConflict, StoreUnavailable)


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def spk(sid: str) -> str:
    return f"SESSION#{sid}"


def evt_sk(sequence: int) -> str:
    return f"EVT#{int(sequence):012d}"


def cmd_sk(actor_id: str, client_command_id: str) -> str:
    return f"CMD#{actor_id}#{client_command_id}"


def check_ids(*values: str) -> None:
    for v in values:
        if "#" in v or not v:
            raise LiveError(422, "INVALID_ID", ID_PATTERN_ERROR)


def is_service(actor_id: str | None) -> bool:
    return actor_id in (SERVICE_ACTOR, GATEWAY_ACTOR) or (actor_id or "").startswith(("auto:", "service:", "agent:", "system"))


def sleep_jitter(attempt: int) -> None:
    time.sleep(min(0.01 * 2 ** attempt, 0.2) * random.random())


# ------------------------------------------------------------------ session dict (the shape live_runtime's pure helpers use)

def session_view(meta: M.SessionItem, seq: M.SeqItem | None = None, widgets: dict | None = None) -> dict:
    stage = {"activity": meta.resolve("stage_activity")}
    if widgets is not None:
        stage["widgets"] = widgets
    return {
        "session_id": str(meta.live_session_id), "plan_id": str(meta.plan_id) if meta.plan_id else None, "title": meta.title,
        "join_code": meta.join_code, "status": meta.status, "control_mode": meta.control_mode, "controller": meta.controller,
        "agent_locked": meta.agent_locked, "state_version": meta.state_version,
        "last_sequence": seq.last_sequence if seq else None, "current_topic_index": meta.current_topic_index,
        "current_scene_index": meta.current_scene_index, "course_limit_seconds": meta.course_limit_seconds,
        "interaction_buffer_seconds": meta.interaction_buffer_seconds, "hard_limit": meta.hard_limit,
        "extension_seconds": meta.extension_seconds, "started_at": meta.started_at, "paused_at": meta.paused_at,
        "paused_total_seconds": meta.paused_total_seconds, "topic_started_at": meta.topic_started_at,
        "completed_at": meta.completed_at, "stage": stage, "topics": meta.resolve("topics") or [],
        "created_by": meta.created_by, "created_at": meta.created_at, "updated_at": meta.updated_at,
    }


def jsonable(value: Any) -> Any:
    return lr._jsonable(value)


# ------------------------------------------------------------------ expression helpers

def and_(*conds: ddb.Cond | None) -> ddb.Cond | None:
    present = [c for c in conds if c is not None]
    if not present:
        return None
    return ddb.Cond(" AND ".join(f"({c.expr})" for c in present), {k: v for c in present for k, v in c.names.items()},
                    {k: v for c in present for k, v in c.values.items()})


def cond(expr: str, **values: Any) -> ddb.Cond:
    """``cond("#s = :s", s="ACTIVE")``-style: ``#name`` placeholders are resolved to the attribute of the same name."""
    names = {f"#{w[1:]}": w[1:] for w in expr.replace("(", " ").replace(")", " ").replace(",", " ").split() if w.startswith("#")}
    return ddb.Cond(expr, names, {f":{k}": v for k, v in values.items()})


def upd(pk: str, sk: str, sets: dict[str, Any] | None = None, *, remove: Iterable[str] = (), where: ddb.Cond | None = None,
        conflict: Exception | None = None, label: str = "", version: bool = True, adds: dict[str, int] | None = None,
        if_absent: dict[str, Any] | None = None) -> ddb.TxOp:
    """An UpdateItem that never creates the item (``attribute_exists(PK)``), stamps ``updated_at`` and bumps ``version``."""
    names: dict[str, str] = {"#upd": "updated_at"}
    values: dict[str, Any] = {":upd": now()}
    sets_x = ["#upd = :upd"]
    for i, (k, v) in enumerate((sets or {}).items()):
        names[f"#s{i}"], values[f":s{i}"] = k, v
        sets_x.append(f"#s{i} = :s{i}")
    for i, (k, v) in enumerate((if_absent or {}).items()):
        names[f"#i{i}"], values[f":i{i}"] = k, v
        sets_x.append(f"#i{i} = if_not_exists(#i{i}, :i{i})")
    if version:
        names["#ver"], values[":z"], values[":one"] = "version", 0, 1
        sets_x.append("#ver = if_not_exists(#ver, :z) + :one")
    expr = "SET " + ", ".join(sets_x)
    rm = []
    for i, k in enumerate(remove):
        names[f"#r{i}"] = k
        rm.append(f"#r{i}")
    if rm:
        expr += " REMOVE " + ", ".join(rm)
    ad = []
    for i, (k, v) in enumerate((adds or {}).items()):
        names[f"#a{i}"], values[f":a{i}"] = k, v
        ad.append(f"#a{i} :a{i}")
    if ad:
        expr += " ADD " + ", ".join(ad)
    guard = and_(ddb.EXISTS, where)
    return ddb.Update(CTX, pk, sk, expr, names=names, values=values, cond=guard, conflict=conflict, label=label)


# ------------------------------------------------------------------ the commit path

def op_key(op: ddb.TxOp) -> tuple[str, str]:
    return (op.item["PK"], op.item["SK"]) if op.kind == "put" else (op.pk, op.sk)


@dataclasses.dataclass
class Ev:
    event_type: str
    payload: dict
    actor_type: str
    actor_id: str | None
    audience: str = "SESSION"
    audience_id: str | None = None
    correlation_id: str | None = None
    causation_id: str | None = None
    event_id: str = dataclasses.field(default_factory=lambda: str(uuid4()))


@dataclasses.dataclass
class Plan:
    """What one command changes, besides the SEQ counter: events, META changes, other items' operations."""

    events: list[Ev] = dataclasses.field(default_factory=list)
    ops: list[ddb.TxOp] = dataclasses.field(default_factory=list)
    meta_set: dict[str, Any] = dataclasses.field(default_factory=dict)
    meta_remove: list[str] = dataclasses.field(default_factory=list)
    bump: bool = False
    require_open: bool = False
    result: dict[str, Any] = dataclasses.field(default_factory=dict)      # merged into the stored/returned command result


def envelope(sid: str, ev: Ev, sequence: int, version: int, at: dt.datetime) -> dict:
    return {"event_id": ev.event_id, "event_type": ev.event_type, "session_id": sid, "sequence": sequence,
            "session_version": version, "correlation_id": ev.correlation_id, "causation_id": ev.causation_id,
            "actor_type": ev.actor_type, "actor_id": ev.actor_id, "audience": ev.audience, "audience_id": ev.audience_id,
            "timestamp": at.isoformat(), "payload": jsonable(ev.payload or {})}


def commit(meta: M.SessionItem, seq: M.SeqItem, plan: Plan, *, receipt: Callable[[list[dict], int, int], M.CmdItem | None] | None = None,
           at: dt.datetime | None = None) -> tuple[list[dict], int, int]:
    """One TransactWriteItems for a plan. Returns ``(event envelopes, session_version, last_sequence)``.

    ``receipt(envelopes, version, last_sequence)`` builds the command receipt written in the same transaction."""
    at = at or now()
    sid = str(meta.live_session_id)
    last = seq.last_sequence
    version = meta.state_version + (1 if plan.bump else 0)
    envelopes = [envelope(sid, ev, last + 1 + i, version, at) for i, ev in enumerate(plan.events)]
    ops: list[ddb.TxOp] = []
    if plan.events:
        ops.append(upd(spk(sid), "SEQ", {"last_sequence": last + len(plan.events)}, version=False,
                       where=cond("#last_sequence = :ls", ls=last), conflict=Retry()))
    if plan.meta_set or plan.meta_remove or plan.bump:
        changes = typed.validate_changes(M.SessionItem, {**plan.meta_set, "state_version": version})
        remove = [*plan.meta_remove, *(a + "_ref" for a in plan.meta_set if a in M.SessionItem.OFFLOADED)]
        ops.append(upd(spk(sid), "META", changes, remove=remove, where=cond("#version = :mv", mv=meta.version),
                       conflict=Retry(), label="session"))
    elif plan.require_open:
        ops.append(ddb.Check(CTX, spk(sid), "META", ddb.Cond("#status IN (:a, :p)", {"#status": "status"},
                                                            {":a": "ACTIVE", ":p": "PAUSED"}),
                             LiveError(409, "SESSION_NOT_ACTIVE", "session is not running")))
    for ev, env in zip(plan.events, envelopes, strict=True):
        item = LiveEvt(PK=spk(sid), SK=evt_sk(env["sequence"]), type="EVT", live_session_id=sid, sequence=env["sequence"],
                       event_id=ev.event_id, event_type=ev.event_type, session_version=version, correlation_id=ev.correlation_id,
                       causation_id=ev.causation_id, actor_type=ev.actor_type, actor_id=ev.actor_id, audience=ev.audience,
                       audience_id=ev.audience_id, payload=env["payload"], created_at=at)
        ops.append(typed.tx_put(item, ddb.NOT_EXISTS, Retry(), label="event"))
    ops.extend(plan.ops)
    cmd = receipt(envelopes, version, last + len(plan.events)) if receipt else None
    if cmd is not None:
        ops.append(typed.tx_put(cmd, ddb.NOT_EXISTS, Retry(), label="receipt"))
    keys = [op_key(o) for o in ops]
    if len(set(keys)) != len(keys):                       # DynamoDB refuses two operations on one item in a transaction
        raise StoreError("live transaction touches an item twice", keys=sorted(k for k in keys if keys.count(k) > 1))
    ddb.transact(ops)
    return envelopes, version, last + len(plan.events)


# ------------------------------------------------------------------ reads

def load_head(sid: str, extra: Iterable[tuple[str, str]] = ()) -> tuple[M.SessionItem, M.SeqItem, dict[tuple[str, str], dict]]:
    """Strongly consistent META + SEQ (+ any extra keys) in one BatchGet."""
    rows = {(r["PK"], r["SK"]): r for r in ddb.batch_get(CTX, [(spk(sid), "META"), (spk(sid), "SEQ"), *extra], consistent=True)}
    meta_raw, seq_raw = rows.get((spk(sid), "META")), rows.get((spk(sid), "SEQ"))
    if meta_raw is None or seq_raw is None:
        raise LiveError(404, "SESSION_NOT_FOUND", "live session not found")
    return M.SessionItem.from_item(meta_raw), M.SeqItem.from_item(seq_raw), rows


def partition(sid_pk: str, prefix: str | None, *, forward: bool = True, max_items: int = 2000) -> list[dict]:
    """Every raw item of a partition whose sort key starts with ``prefix`` (all of it when None; strong reads, bounded)."""
    out: list[dict] = []
    token = None
    while len(out) < max_items:
        page = ddb.query_page(CTX, sid_pk, sk_begins=prefix or None, forward=forward, limit=200, next_token=token, consistent=True)
        out += page["items"]
        token = page["next_token"]
        if not token:
            break
    return out


def parse(items: Iterable[dict]) -> list[Any]:
    from mathbank_rest.models import base

    return [base.model_for(CTX, r["type"]).from_item(r) for r in items]


def participant_dict(p: M.PartItem) -> dict:
    return {"participant_id": p.participant_id, "role": p.role, "student_id": str(p.student_id) if p.student_id else None,
            "display_name": p.display_name, "group_id": p.group_id, "control_mode": p.control_mode, "confused": p.confused}


def aggregate_of(act: M.ActItem, responses: list[M.RespItem], status: str | None = None) -> dict:
    """The activity aggregate (same keys as ``live_runtime.aggregate``), from the ACT snapshot and its RESP items."""
    from mathbank_rest import activity_scoring as scoring

    public = act.resolve("public") or {}
    options = public.get("options") or []
    key = act.resolve("answer_key") or {}
    counts = {scoring.option_key(o): 0 for o in options}
    confidences, correct = [], []
    for r in responses:
        resp = r.resolve("response") or {}
        choice = resp.get("option")
        for c in choice if isinstance(choice, list) else [choice]:
            if c is not None:
                counts[str(c)] = counts.get(str(c), 0) + 1
        if r.confidence is not None:
            confidences.append(int(r.confidence))
        if r.is_correct is not None:
            correct.append(bool(r.is_correct))
    total = len(responses)
    pct = {k: round(100.0 * v / total, 1) if total else 0.0 for k, v in counts.items()}
    rate = (sum(correct) / len(correct)) if correct else None
    branch = next(name for name, floor in lr.BRANCHES if rate >= floor) if rate is not None else None
    return {"activity_instance_id": str(act.activity_instance_id), "status": status or act.status, "prompt": public.get("prompt"),
            "activity_type": public.get("activity_type"), "response_count": total, "option_counts": counts,
            "option_percentages": pct,
            "average_confidence": round(sum(confidences) / len(confidences), 2) if confidences else None,
            "correct_rate": round(rate, 3) if rate is not None else None, "recommended_branch": branch,
            "correct_option": scoring.live_correct_option(options, key)}
