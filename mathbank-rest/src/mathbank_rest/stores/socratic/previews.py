"""Synthetic previews of the DynamoDB Socratic store (requirement 70 C5 W-SO5..W-SO7, S8..S11).

The business rules stay in ``socratic_preview`` (routing, scoring, the public screen); this module is "load, pure transition,
commit". A PREVIEW item holds the position and the CAS counter ``state_version``; every accepted command appends an immutable
``EV#<n>`` item with the exact DTO it returned (so an identical retry replays it) and an ``IDEMP#<key>`` sentinel, in one transaction
that also re-checks that the pinned draft hash is still the workflow's. Previews expire by TTL; an expired preview reads as 404.
Private fields (``activity_snapshot``, ``response``, ``evidence``, ``result``) are never projected into a listing or the history.
"""
from __future__ import annotations

import time
from uuid import UUID, uuid4

from mathbank_rest.config import settings
from mathbank_rest.models.manual.socratic import (
    PreviewEventItem,
    PreviewIdempItem,
    PreviewItem,
    WorkflowItem,
)
from mathbank_rest.socratic_auth import StaffActor, fail
from mathbank_rest.socratic_contracts import (
    PreviewCommand,
    Program,
    Respond,
    Simulate,
    Transition,
    content_digest,
)
from mathbank_rest.socratic_preview import (
    NON_STARTABLE,
    _dto,
    _node,
    assist_apply,
    close_apply,
    command_request_hash,
    reachable_nodes,
    respond_apply,
    reveal_apply,
    transition_apply,
)
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.audit import audit_op
from mathbank_rest.stores.socratic import sources
from mathbank_rest.stores.socratic.common import (
    CTX,
    audit_entry,
    guarded,
    load_revision,
    load_workflow,
    preview_pk,
    query_projected,
    tx_token,
    wf_pk,
)
from mathbank_rest.stores.socratic.errors import ReplayRace, SocraticConflict

_HISTORY_FIELDS = ["SK", "node_key", "decision_source", "reason", "from_key", "to_key", "outcome", "rule_id", "assisted"]
_HISTORY_KEYS = ("node_key", "decision_source", "reason", "from_key", "to_key", "outcome", "rule_id", "assisted")
_HISTORY_PAGES = 10


class _PreviewMoved(SocraticConflict):
    """``state_version`` / status / owner condition failed (the reason is decided by a re-read)."""

    def __init__(self):
        super().__init__(409, "SOCRATIC_PREVIEW_STALE", "Preview advanced; reload its current state.")


def _draft_check(item_hash: str, owner: str, workflow_id, *, code: str, message: str, archived_ok: bool = False) -> ddb.TxOp:
    guard = "" if archived_ok else " AND attribute_not_exists(archived_at)"
    return ddb.Check(CTX, wf_pk(workflow_id), "WF", ddb.Cond(f"owner_id = :o AND content_hash = :h{guard}",
                                                              values={":o": owner, ":h": item_hash}),
                     SocraticConflict(409, code, message))


def _event(preview_id, version: int, action: str, key: str | None, request_hash: str, event: dict, result: dict, response, evidence,
           now: str, ttl: int) -> PreviewEventItem:
    return PreviewEventItem(
        PK=preview_pk(preview_id), SK=f"EV#{version:010d}", preview_id=preview_id, state_version=version, action=action,
        idempotency_key=key, request_hash=request_hash, node_key=event["node_key"], from_key=event.get("from_key"),
        to_key=event.get("to_key"), outcome=event.get("outcome"), rule_id=event.get("rule_id"),
        decision_source=event["decision_source"], reason=event["reason"], assisted=bool(event.get("assisted", False)),
        response=response, evidence=evidence if evidence is not None else {}, result=result, created_at=now, ttl=ttl)


class PreviewsDynamoDB:
    # ------------------------------------------------------------------ loads

    def _load(self, preview_id: UUID, actor: StaffActor) -> PreviewItem:
        item = typed.get(PreviewItem, preview_pk(preview_id), "PREVIEW")
        if item is None or item.owner_id != actor.actor_id or (item.ttl is not None and item.ttl < time.time()):
            raise fail(404, "SOCRATIC_PREVIEW_NOT_FOUND", "Preview not found.")
        return item

    @staticmethod
    def _state(item: PreviewItem) -> dict:
        return {"preview_id": item.preview_id, "workflow_id": item.workflow_id, "workflow_revision": item.workflow_revision,
                "content_hash": item.content_hash, "activity_snapshot": item.resolve("activity_snapshot") or {},
                "state_version": item.state_version, "current_node_key": item.current_node_key, "status": item.status,
                "transitions_used": item.transitions_used, "hint_level": item.hint_level, "revealed": item.revealed,
                "feedback": item.resolve("feedback")}

    @staticmethod
    def _program(item: PreviewItem) -> Program:
        return Program.model_validate(load_revision(item.workflow_id, item.workflow_revision).resolve("program"))

    @staticmethod
    def _history(preview_id) -> list[dict]:
        out, token = [], None
        for _ in range(_HISTORY_PAGES):
            page = query_projected(preview_pk(preview_id), _HISTORY_FIELDS, sk_between=("EV#0000000002", "EV#9999999999"), limit=200,
                                   next_token=token)
            out += [{k: r.get(k) for k in _HISTORY_KEYS} | {"assisted": bool(r.get("assisted", False))} for r in page["items"]]
            token = page["next_token"]
            if not token:
                break
        return out

    # ------------------------------------------------------------------ reads

    @guarded
    def get_preview(self, preview_id: UUID, actor: StaffActor) -> dict:
        item = self._load(preview_id, actor)
        return _dto(self._state(item), self._program(item), self._history(preview_id))

    @guarded
    def list_workflow_previews(self, workflow_id: UUID, actor: StaffActor, limit: int = 50, next_token: str | None = None) -> dict:
        load_workflow(workflow_id, actor)
        page = ddb.query_page(CTX, f"OWNER#{actor.actor_id}#WF#{workflow_id}", index="GSI2", forward=False, limit=limit,
                              next_token=next_token)
        return {"previews": [{"preview_id": r["PK"].removeprefix("PREVIEW#"), "workflow_revision": r["workflow_revision"],
                              "content_hash": r["content_hash"], "state_version": r["state_version"], "status": r["status"],
                              "created_at": r["created_at"]} for r in page["items"]], "next_token": page["next_token"]}

    # ------------------------------------------------------------------ W-SO5 start

    @guarded
    def start_preview(self, workflow_id: UUID, body: Simulate, actor: StaffActor) -> dict:
        wf = load_workflow(workflow_id, actor)
        rev = load_revision(workflow_id, wf.revision)
        if rev.content_hash != body.expected_hash or wf.archived_at is not None:
            raise fail(409, "SOCRATIC_DRAFT_STALE", "Draft changed; save and restart the preview.")
        program = Program.model_validate(rev.resolve("program"))
        strategy = self._strategy(program.strategy_code)
        dependencies, guards = sources.dependency_snapshot(program, wf.domain, strategy)
        stored = rev.resolve("dependencies")
        if dependencies != stored:
            raise fail(409, "SOCRATIC_SOURCE_STALE", "Source dependencies changed; save a new explicit revision.")
        start = body.start_node_key or program.entry
        if start not in reachable_nodes(program) or (start != program.entry and _node(program, start).type in NON_STARTABLE):
            raise fail(422, "SOCRATIC_START_INVALID", "Start from the entry or a reachable activity node.")
        snapshot, activity_guards = sources.snapshot_all(program, stored["source"].get("problem_id"))
        preview_id, now = uuid4(), ddb.now_iso()
        ttl = ddb.epoch_after(settings.socratic_preview_retention_days)
        state = {"preview_id": preview_id, "workflow_id": workflow_id, "workflow_revision": rev.revision,
                 "content_hash": rev.content_hash, "activity_snapshot": snapshot, "state_version": 1, "current_node_key": start,
                 "status": "COMPLETE" if _node(program, start).type == "COMPLETE" else "ACTIVE", "transitions_used": 0,
                 "hint_level": 0, "revealed": False, "feedback": None}
        result = _dto(state, program, [])
        item = PreviewItem(
            PK=preview_pk(preview_id), SK="PREVIEW", GSI2PK=f"OWNER#{actor.actor_id}#WF#{workflow_id}",
            GSI2SK=f"CREATED#{now}#{preview_id}", preview_id=preview_id, owner_id=actor.actor_id, workflow_id=workflow_id,
            workflow_revision=rev.revision, content_hash=rev.content_hash, activity_snapshot=snapshot, state_version=1,
            current_node_key=start, status=state["status"], transitions_used=0, hint_level=0, revealed=False, synthetic=True,
            created_at=now, updated_at=now, ttl=ttl)
        reason = "Synthetic preview started" + (" from the requested resource." if body.start_node_key else ".")
        start_event = _event(preview_id, 1, "START", None, content_digest(body.model_dump(mode="json")),
                             {"node_key": start, "decision_source": "PREVIEW_START", "reason": reason}, result, None, None, now, ttl)
        ops = [typed.tx_put(item, ddb.NOT_EXISTS), typed.tx_put(start_event, ddb.NOT_EXISTS),
               _draft_check(rev.content_hash, actor.actor_id, workflow_id, code="SOCRATIC_DRAFT_STALE",
                            message="Draft changed; save and restart the preview."), *guards, *activity_guards,
               audit_op(audit_entry(actor, "SOCRATIC_PREVIEW_STARTED", "SOCRATIC_WORKFLOW", workflow_id,
                                    after={"preview_id": str(preview_id), "revision": rev.revision, "start_node_key": start}))]
        ddb.transact(ops, token=tx_token(actor.actor_id, "PREVIEW_START", workflow_id, preview_id))
        return result

    # ------------------------------------------------------------------ W-SO6 commands, W-SO7 close

    @guarded
    def respond_preview(self, preview_id: UUID, body: Respond, actor: StaffActor) -> dict:
        return self._command(preview_id, "RESPOND", body, actor, respond_apply(body))

    @guarded
    def assist_preview(self, preview_id: UUID, body: PreviewCommand, actor: StaffActor) -> dict:
        return self._command(preview_id, "ASSIST", body, actor, assist_apply(body))

    @guarded
    def reveal_preview(self, preview_id: UUID, body: PreviewCommand, actor: StaffActor) -> dict:
        return self._command(preview_id, "REVEAL", body, actor, reveal_apply(body))

    @guarded
    def transition_preview(self, preview_id: UUID, body: Transition, actor: StaffActor) -> dict:
        return self._command(preview_id, "TRANSITION", body, actor, transition_apply(body))

    @guarded
    def close_preview(self, preview_id: UUID, body: PreviewCommand, actor: StaffActor) -> dict:
        return self._command(preview_id, "CLOSE", body, actor, close_apply(body), audited=True)

    def _replay_command(self, preview_id: UUID, key: str, request_hash: str) -> dict | None:
        prior = typed.get(PreviewIdempItem, preview_pk(preview_id), f"IDEMP#{key}")
        if prior is None:
            return None
        if prior.request_hash != request_hash:
            raise fail(409, "SOCRATIC_IDEMPOTENCY_CONFLICT", "This idempotency key was used with different input.")
        return typed.require(PreviewEventItem, preview_pk(preview_id), f"EV#{prior.state_version:010d}").resolve("result")

    def _command(self, preview_id: UUID, action: str, body: PreviewCommand, actor: StaffActor, apply, *, audited: bool = False) -> dict:
        request_hash = command_request_hash(action, body)
        item = self._load(preview_id, actor)
        if (replayed := self._replay_command(preview_id, body.idempotency_key, request_hash)) is not None:
            return replayed
        if body.expected_version != item.state_version:
            raise fail(409, "SOCRATIC_PREVIEW_STALE", "Preview advanced; reload its current state.")
        wf = typed.get(WorkflowItem, wf_pk(item.workflow_id), "WF")
        if wf is None or wf.owner_id != actor.actor_id or wf.content_hash != item.content_hash:
            raise fail(409, "SOCRATIC_PREVIEW_DRAFT_CHANGED", "The draft was saved since this preview started; restart it.")
        if item.status != "ACTIVE":
            raise fail(409, "SOCRATIC_PREVIEW_COMPLETE", "This preview has ended; start a new one.")
        program, state = self._program(item), self._state(item)
        event, response, evidence = apply(state, program)
        expected, state["state_version"] = item.state_version, item.state_version + 1
        history = self._history(preview_id) + [{k: event.get(k) for k in _HISTORY_KEYS[:-1]} | {"assisted": event.get("assisted", False)}]
        result = _dto(state, program, history)
        now, ttl = ddb.now_iso(), item.ttl or ddb.epoch_after(settings.socratic_preview_retention_days)
        pk, version = preview_pk(preview_id), state["state_version"]
        changes = typed.validate_changes(PreviewItem, {
            "state_version": version, "current_node_key": state["current_node_key"], "status": state["status"],
            "transitions_used": state["transitions_used"], "hint_level": state["hint_level"], "revealed": state["revealed"],
            "updated_at": now, **({"feedback": state["feedback"]} if state["feedback"] is not None else {})})
        names, values, sets = {"#fr": "feedback_ref"}, {":expected": expected, ":active": "ACTIVE", ":owner": actor.actor_id}, []
        for i, (attr, value) in enumerate(changes.items()):
            names[f"#c{i}"], values[f":c{i}"] = attr, value
            sets.append(f"#c{i} = :c{i}")
        remove = ["#fr"]
        if state["feedback"] is None:
            names["#fb"] = "feedback"
            remove.append("#fb")
        names["#sv"], names["#st"] = "state_version", "status"
        advance = ddb.Update(CTX, pk, "PREVIEW", f"SET {', '.join(sets)} REMOVE {', '.join(remove)}", names=names, values=values,
                             cond=ddb.Cond("#sv = :expected AND #st = :active AND owner_id = :owner"), conflict=_PreviewMoved(),
                             label="preview")
        record = _event(preview_id, version, action, body.idempotency_key, request_hash, event, result, response, evidence, now, ttl)
        idemp = PreviewIdempItem(PK=pk, SK=f"IDEMP#{body.idempotency_key}", preview_id=preview_id,
                                 idempotency_key=body.idempotency_key, request_hash=request_hash, state_version=version,
                                 created_at=now, ttl=ttl)
        ops = [advance, typed.tx_put(record, ddb.NOT_EXISTS, _PreviewMoved(), "event"),
               typed.tx_put(idemp, ddb.NOT_EXISTS, ReplayRace("idempotency sentinel exists"), "idempotency"),
               _draft_check(item.content_hash, actor.actor_id, item.workflow_id, code="SOCRATIC_PREVIEW_DRAFT_CHANGED",
                            message="The draft was saved since this preview started; restart it.", archived_ok=True)]
        if audited:
            ops.append(audit_op(audit_entry(actor, "SOCRATIC_PREVIEW_CLOSED", "SOCRATIC_WORKFLOW", item.workflow_id,
                                            key=body.idempotency_key, after={"preview_id": str(preview_id), "state_version": version})))
        try:
            ddb.transact(ops, token=tx_token(actor.actor_id, action, preview_id, body.idempotency_key, version))
        except ReplayRace:
            if (replayed := self._replay_command(preview_id, body.idempotency_key, request_hash)) is not None:
                return replayed
            raise
        except _PreviewMoved:
            current = self._load(preview_id, actor)
            if current.status != "ACTIVE":
                raise fail(409, "SOCRATIC_PREVIEW_COMPLETE", "This preview has ended; start a new one.") from None
            raise
        return result
