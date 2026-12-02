"""Drafts, strategies and strategy reviews of the DynamoDB Socratic store (requirement 70 C5 W-SO1..W-SO4, W-SO8, S1..S7, S12).

Every write is one ``TransactWriteItems``: the idempotency receipt (COMMAND), the item changes, ConditionChecks on the strategy and on
the canonical sources that were read, and the ``mb-audit`` row. A draft is owned: ``owner_id`` is checked on the read and again in the
write's condition, so another staff member's draft is indistinguishable from a missing one.
"""
from __future__ import annotations

from uuid import UUID, uuid4

from mathbank_rest.models.manual.socratic import (
    CommandItem,
    RevisionItem,
    StrategyItem,
    StrategyReview,
    StrategyReviewHead,
    WorkflowItem,
)
from mathbank_rest.socratic_auth import StaffActor, fail
from mathbank_rest.socratic_contracts import (
    ArchiveWorkflow,
    CreateWorkflow,
    Program,
    RenameWorkflow,
    ReviewStrategy,
    Strategy,
    UpdateWorkflow,
    Validation,
    Workflow,
    WorkflowSummary,
    content_digest,
    initial_program,
)
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.audit import audit_op
from mathbank_rest.stores.socratic import sources
from mathbank_rest.stores.socratic.common import (
    CTX,
    MAX_OFFSET,
    audit_entry,
    dto,
    guarded,
    load_revision,
    load_workflow,
    owner_pk,
    query_projected,
    rev_sk,
    tx_token,
    wf_pk,
)
from mathbank_rest.stores.socratic.errors import ReplayRace, SocraticConflict


class _WorkflowMoved(SocraticConflict):
    """The workflow pointer did not match the write's owner / hash / archive condition (the reason is decided by a re-read)."""

    def __init__(self):
        super().__init__(409, "SOCRATIC_DRAFT_STALE", "Draft changed; reload before saving.")


def _stale() -> SocraticConflict:
    return SocraticConflict(409, "SOCRATIC_DRAFT_STALE", "Draft changed; reload before saving.")


def _strategy_checks(code: str, domain: str) -> list[ddb.TxOp]:
    return [
        ddb.Check(CTX, f"STRATEGY#{code}", "STRATEGY", ddb.Cond("#d = :d AND #st = :draft", {"#d": "domain", "#st": "status"},
                                                                  {":d": domain, ":draft": "DRAFT"}),
                  SocraticConflict(422, "SOCRATIC_STRATEGY_MISMATCH", "Choose a strategy in this workflow's domain.")),
        ddb.Check(CTX, f"DOMAIN#{domain}", "DOMAIN", ddb.EXISTS,
                  SocraticConflict(422, "SOCRATIC_DOMAIN_INVALID", "Choose a registered Socratic domain.")),
    ]


class DraftsDynamoDB:
    # ------------------------------------------------------------------ strategies and sources (S1-S3, S14)

    def _strategy(self, code: str) -> dict | None:
        item = typed.get(StrategyItem, f"STRATEGY#{code}", "STRATEGY")
        if item is None:
            return None
        return {"code": item.code, "domain": item.domain, "label": item.label, "status": item.status,
                "phases": item.resolve("phases") or [], "provenance": item.provenance}

    def _first_strategy_code(self, domain: str) -> str | None:
        page = ddb.query_page(CTX, "STRATEGIES", index="GSI1", sk_begins=f"DOMAIN#{domain}#", limit=1)["items"]
        return page[0]["PK"].removeprefix("STRATEGY#") if page else None

    @guarded
    def list_strategies(self) -> list[Strategy]:
        out, token = [], None
        while True:
            page = ddb.query_page(CTX, "STRATEGIES", index="GSI1", limit=200, next_token=token)
            for raw in page["items"]:
                if "phases" not in raw:                                  # offloaded: not projected into the index
                    raw = {**raw, **(self._strategy(raw["PK"].removeprefix("STRATEGY#")) or {})}
                out.append(Strategy.model_validate({k: raw[k] for k in ("code", "domain", "label", "status", "phases")}))
            token = page["next_token"]
            if not token:
                return out

    @guarded
    def list_resources(self, q: str, limit: int, offset: int) -> dict:
        return sources.resources(q, limit, offset)

    @guarded
    def read_ready(self) -> None:
        meta = ddb.get_item(CTX, "META#SCHEMA", "META")
        if not meta or meta.get("schema") != "dynamodb-v1":
            from fastapi import HTTPException

            raise HTTPException(503, "Socratic schema is not ready.")

    # ------------------------------------------------------------------ reads (S4-S7)

    @guarded
    def get_workflow(self, workflow_id: UUID, actor: StaffActor, revision: int | None = None) -> Workflow:
        wf = load_workflow(workflow_id, actor)
        return dto(wf, load_revision(workflow_id, revision or wf.revision))

    @guarded
    def list_workflows(self, actor: StaffActor, limit: int, offset: int = 0, *, archived: bool = False,
                       next_token: str | None = None) -> dict:
        if offset > MAX_OFFSET and not next_token:
            raise fail(422, "SOCRATIC_OFFSET_TOO_LARGE", "Use next_token to page this far into the list.")
        prefix, pk = ("ARCHIVED#" if archived else "ACTIVE#"), owner_pk(actor.actor_id)
        skip = 0 if next_token else offset
        seen, token = [], next_token
        while len(seen) < skip + limit + 1:
            page = ddb.query_page(CTX, pk, index="GSI1", sk_begins=prefix, forward=False,
                                  limit=min(200, skip + limit + 1 - len(seen)), next_token=token)
            seen += page["items"]
            token = page["next_token"]
            if not token:
                break
        window = seen[skip:skip + limit]
        has_more = len(seen) > skip + limit
        resume = None
        if has_more and window:
            last = window[-1]
            resume = ddb.sign_token({"t": ddb.table_name(CTX), "i": "GSI1", "p": pk, "f": False,
                                     "k": {k: last[k] for k in ("PK", "SK", "GSI1PK", "GSI1SK")}})
        summaries = [WorkflowSummary.model_validate({
            "workflow_id": r["PK"].removeprefix("WF#"), "title": r["title"], "domain": r["domain"], "revision": r["revision"],
            "content_hash": r["content_hash"], "updated_at": r["updated_at"]}) for r in window]
        return {"workflows": summaries, "has_more": has_more, "next_token": resume}

    @guarded
    def list_workflow_revisions(self, workflow_id: UUID, actor: StaffActor, limit: int = 50, next_token: str | None = None) -> dict:
        load_workflow(workflow_id, actor)
        page = query_projected(wf_pk(workflow_id), ["PK", "SK", "revision", "content_hash", "author_id", "strategy_code", "created_at"],
                               sk_begins="REV#", forward=False, limit=limit, next_token=next_token)
        return {"revisions": [{k: r[k] for k in ("revision", "content_hash", "author_id", "strategy_code", "created_at")}
                              for r in page["items"]], "next_token": page["next_token"]}

    # ------------------------------------------------------------------ receipts

    def _replay(self, actor: StaffActor, sk: str, request_hash: str) -> Workflow | None:
        receipt = typed.get(CommandItem, owner_pk(actor.actor_id), sk)
        if receipt is None:
            return None
        if receipt.request_hash != request_hash:
            raise fail(409, "SOCRATIC_IDEMPOTENCY_CONFLICT", "This idempotency key was used with different input.")
        wf = load_workflow(receipt.workflow_id, actor)
        return dto(wf, load_revision(receipt.workflow_id, receipt.revision))

    def _receipt(self, actor: StaffActor, sk: str, operation: str, key: str, request_hash: str, now: str, **fields) -> ddb.TxOp:
        return typed.tx_put(CommandItem(PK=owner_pk(actor.actor_id), SK=sk, owner_id=actor.actor_id, operation=operation,
                                        idempotency_key=key, request_hash=request_hash, created_at=now, **fields),
                            ddb.NOT_EXISTS, ReplayRace("receipt exists"), "receipt")

    def _commit(self, ops: list[ddb.TxOp], actor: StaffActor, sk: str, request_hash: str, token: str) -> Workflow | None:
        """Commit; a concurrent identical request (receipt exists) is answered by replaying it."""
        try:
            ddb.transact(ops, token=token)
        except ReplayRace:
            replay = self._replay(actor, sk, request_hash)
            if replay is None:
                raise
            return replay
        return None

    # ------------------------------------------------------------------ W-SO1 create

    @guarded
    def create_workflow(self, body: CreateWorkflow, actor: StaffActor, key: str) -> Workflow:
        request_hash = content_digest(body.model_dump(mode="json"))
        cmd_sk = f"CMD#CREATE#{key}"
        if (replay := self._replay(actor, cmd_sk, request_hash)):
            return replay
        code = self._first_strategy_code(body.domain)
        if not code:
            raise fail(422, "SOCRATIC_DOMAIN_INVALID", "Choose a registered Socratic domain.")
        program = initial_program(code)
        dependencies, guards = sources.dependency_snapshot(program, body.domain, self._strategy(code))
        digest = content_digest({"title": body.title, "domain": body.domain, "program": program.model_dump(mode="json"),
                                 "dependencies": dependencies})
        workflow_id, now = uuid4(), ddb.now_iso()
        wf = WorkflowItem(PK=wf_pk(workflow_id), SK="WF", GSI1PK=owner_pk(actor.actor_id), GSI1SK=f"ACTIVE#{now}#{workflow_id}",
                          workflow_id=workflow_id, owner_id=actor.actor_id, title=body.title, domain=body.domain, revision=1,
                          content_hash=digest, prototype_only=True, created_at=now, updated_at=now, version=1)
        rev = self._revision_item(workflow_id, 1, digest, actor, program, dependencies, now)
        ops = [self._receipt(actor, cmd_sk, "CREATE", key, request_hash, now, workflow_id=workflow_id, revision=1, content_hash=digest),
               typed.tx_put(wf, ddb.NOT_EXISTS), typed.tx_put(rev, ddb.NOT_EXISTS), *_strategy_checks(code, body.domain), *guards,
               audit_op(audit_entry(actor, "SOCRATIC_DRAFT_SAVED", "SOCRATIC_WORKFLOW", workflow_id, key=key,
                                    after={"revision": 1, "content_hash": digest, "prototype_only": True}))]
        return self._commit(ops, actor, cmd_sk, request_hash, tx_token(actor.actor_id, "CREATE", key, digest)) or dto(wf, rev)

    @staticmethod
    def _revision_item(workflow_id, revision: int, digest: str, actor: StaffActor, program: Program, dependencies: dict, now: str):
        source = program.source
        return RevisionItem(PK=wf_pk(workflow_id), SK=rev_sk(revision), workflow_id=workflow_id, revision=revision, content_hash=digest,
                            author_id=actor.actor_id, strategy_code=program.strategy_code, program=program.model_dump(mode="json"),
                            dependencies=dependencies, problem_id=dependencies["source"].get("problem_id"),
                            solution_id=source.solution_id, solution_revision=source.solution_revision,
                            route_release_id=source.route_release_id, created_at=now)

    # ------------------------------------------------------------------ W-SO2 update, W-SO3 rename

    @guarded
    def update_workflow(self, workflow_id: UUID, body: UpdateWorkflow, actor: StaffActor, key: str) -> Workflow:
        return self._save(workflow_id, actor, key, "UPDATE", body.expected_hash, body.program, None,
                          content_digest(body.model_dump(mode="json")), "SOCRATIC_DRAFT_SAVED")

    @guarded
    def rename_workflow(self, workflow_id: UUID, body: RenameWorkflow, actor: StaffActor, key: str) -> Workflow:
        return self._save(workflow_id, actor, key, "UPDATE", body.expected_hash, None, body.title,
                          content_digest(body.model_dump(mode="json")), "SOCRATIC_DRAFT_RENAMED")

    def _save(self, workflow_id: UUID, actor: StaffActor, key: str, operation: str, expected_hash: str, program: Program | None,
              title: str | None, request_hash: str, action: str) -> Workflow:
        cmd_sk = f"CMD#UPDATE#{workflow_id}#{key}"
        if (replay := self._replay(actor, cmd_sk, request_hash)):
            return replay
        wf = load_workflow(workflow_id, actor)
        if wf.archived_at is not None:
            raise fail(409, "SOCRATIC_DRAFT_ARCHIVED", "Archived drafts cannot be saved; reactivate it first.")
        if wf.content_hash != expected_hash:
            raise fail(409, "SOCRATIC_DRAFT_STALE", "Draft changed; reload before saving.")
        current = load_revision(workflow_id, wf.revision)
        old_program = Program.model_validate(current.resolve("program"))
        program = program or old_program
        code = program.strategy_code
        dependencies, guards = sources.dependency_snapshot(program, wf.domain, self._strategy(code))
        if program.source == old_program.source and dependencies["source"] != current.resolve("dependencies")["source"]:
            raise fail(409, "SOCRATIC_SOURCE_STALE", "Source content changed; explicitly reselect its revision.")
        new_title = title or wf.title
        digest = content_digest({"title": new_title, "domain": wf.domain, "program": program.model_dump(mode="json"),
                                 "dependencies": dependencies})
        revision, now = wf.revision + 1, ddb.now_iso()
        rev = self._revision_item(workflow_id, revision, digest, actor, program, dependencies, now)
        changes = typed.validate_changes(WorkflowItem, {"revision": revision, "content_hash": digest, "title": new_title,
                                                        "updated_at": now, "GSI1SK": f"ACTIVE#{now}#{workflow_id}"})
        names, values, sets = {"#ver": "version"}, {":zero": 0, ":one": 1, ":owner": actor.actor_id, ":expected": expected_hash}, []
        for i, (attr, value) in enumerate(changes.items()):
            names[f"#c{i}"], values[f":c{i}"] = attr, value
            sets.append(f"#c{i} = :c{i}")
        sets.append("#ver = if_not_exists(#ver, :zero) + :one")
        move = ddb.Update(CTX, wf.PK, "WF", "SET " + ", ".join(sets), names=names, values=values,
                          cond=ddb.Cond("owner_id = :owner AND content_hash = :expected AND attribute_not_exists(archived_at)"),
                          conflict=_WorkflowMoved(), label="workflow")
        ops = [self._receipt(actor, cmd_sk, operation, key, request_hash, now, workflow_id=workflow_id, revision=revision,
                             content_hash=digest),
               typed.tx_put(rev, ddb.NOT_EXISTS, _stale(), "revision"), move, *_strategy_checks(code, wf.domain)[:1], *guards,
               audit_op(audit_entry(actor, action, "SOCRATIC_WORKFLOW", workflow_id, key=key,
                                    after={"revision": revision, "content_hash": digest, "prototype_only": True}))]
        try:
            replay = self._commit(ops, actor, cmd_sk, request_hash, tx_token(actor.actor_id, operation, workflow_id, key, digest))
        except _WorkflowMoved:
            self._explain_move(workflow_id, actor)
            raise
        if replay:
            return replay
        return dto(wf.model_copy(update={"title": new_title}), rev)

    def _explain_move(self, workflow_id: UUID, actor: StaffActor) -> None:
        """A failed workflow condition is a missing/foreign draft (404), an archived one (409) or a hash that moved (409)."""
        wf = load_workflow(workflow_id, actor)
        if wf.archived_at is not None:
            raise fail(409, "SOCRATIC_DRAFT_ARCHIVED", "Archived drafts cannot be saved; reactivate it first.")

    # ------------------------------------------------------------------ W-SO4 archive / reactivate

    @guarded
    def archive_workflow(self, workflow_id: UUID, body: ArchiveWorkflow, actor: StaffActor, key: str) -> Workflow:
        return self._set_archived(workflow_id, body, actor, key, archive=True)

    @guarded
    def reactivate_workflow(self, workflow_id: UUID, body: ArchiveWorkflow, actor: StaffActor, key: str) -> Workflow:
        return self._set_archived(workflow_id, body, actor, key, archive=False)

    def _set_archived(self, workflow_id: UUID, body: ArchiveWorkflow, actor: StaffActor, key: str, *, archive: bool) -> Workflow:
        operation = "ARCHIVE" if archive else "REACTIVATE"
        request_hash = content_digest(body.model_dump(mode="json"))
        cmd_sk = f"CMD#{operation}#{workflow_id}#{key}"
        if (replay := self._replay(actor, cmd_sk, request_hash)):
            return replay
        wf = load_workflow(workflow_id, actor)
        if (wf.archived_at is not None) == archive:
            return dto(wf, load_revision(workflow_id, wf.revision))           # already in the target state: idempotent
        now, updated = ddb.now_iso(), ddb.encode(wf.updated_at)
        names = {"#ver": "version", "#g": "GSI1SK", "#ab": "archived_by", "#aa": "archived_at"}
        values = {":zero": 0, ":one": 1, ":owner": actor.actor_id, ":expected": body.expected_hash,
                  ":g": f"{'ARCHIVED' if archive else 'ACTIVE'}#{updated}#{workflow_id}"}
        if archive:
            expr = "SET #aa = :now, #ab = :owner, #g = :g, #ver = if_not_exists(#ver, :zero) + :one"
            values[":now"] = now
            guard = "attribute_not_exists(archived_at)"
        else:
            expr = "SET #g = :g, #ver = if_not_exists(#ver, :zero) + :one REMOVE #aa, #ab"
            guard = "attribute_exists(archived_at)"
        move = ddb.Update(CTX, wf.PK, "WF", expr, names=names, values=values,
                          cond=ddb.Cond(f"owner_id = :owner AND content_hash = :expected AND {guard}"), conflict=_WorkflowMoved(),
                          label="workflow")
        ops = [self._receipt(actor, cmd_sk, operation, key, request_hash, now, workflow_id=workflow_id, revision=wf.revision,
                             content_hash=wf.content_hash),
               move, audit_op(audit_entry(actor, f"SOCRATIC_DRAFT_{operation}D", "SOCRATIC_WORKFLOW", workflow_id, key=key,
                                          after={"revision": wf.revision, "content_hash": wf.content_hash}))]
        try:
            replay = self._commit(ops, actor, cmd_sk, request_hash, tx_token(actor.actor_id, operation, workflow_id, key))
        except _WorkflowMoved:
            self._explain_move(workflow_id, actor)
            raise
        return replay or dto(wf, load_revision(workflow_id, wf.revision))

    # ------------------------------------------------------------------ validation (no write)

    @guarded
    def validate_workflow(self, workflow_id: UUID, expected_hash: str, actor: StaffActor) -> Validation:
        from mathbank_rest.socratic_preview import reachable_nodes

        wf = load_workflow(workflow_id, actor)
        rev = load_revision(workflow_id, wf.revision)
        if rev.content_hash != expected_hash:
            raise fail(409, "SOCRATIC_DRAFT_STALE", "Draft changed; reload before validating.")
        program = Program.model_validate(rev.resolve("program"))
        stored = rev.resolve("dependencies")
        dependencies, _ = sources.dependency_snapshot(program, wf.domain, self._strategy(program.strategy_code))
        findings = []
        if dependencies != stored:
            findings.append("Source dependencies changed; save a new explicitly selected revision.")
        if not program.source.solution_id:
            findings.append("Select an explicit canonical solution revision.")
        reachable = reachable_nodes(program)
        if any(node.key not in reachable for node in program.nodes):
            findings.append("Every authored node must be reachable from START.")
        if not any(node.key in reachable and node.type == "COMPLETE" for node in program.nodes):
            findings.append("No reachable completion.")
        findings += sources.activity_findings(program, stored["source"].get("problem_id"))
        return Validation(valid=not findings, findings=findings)

    # ------------------------------------------------------------------ W-SO8 strategy reviews (ORC-E04)

    @guarded
    def list_strategy_reviews(self, code: str, limit: int = 50, next_token: str | None = None) -> dict:
        if self._strategy(code) is None:
            raise fail(404, "SOCRATIC_STRATEGY_NOT_FOUND", "Strategy not found.")
        page = typed.query(StrategyReview, f"STRATEGY#{code}", sk_begins="REVIEW#", forward=False, limit=limit, next_token=next_token)
        head = typed.get(StrategyReviewHead, f"STRATEGY#{code}", "REVIEW_HEAD")
        return {"reviews": [self._review_dto(r) for r in page.items], "latest_decision": head.latest_decision if head else None,
                "next_token": page.next_token}

    @staticmethod
    def _review_dto(item: StrategyReview) -> dict:
        return {"review_id": item.review_id, "strategy_code": item.strategy_code, "decision": item.decision,
                "reviewer_id": item.reviewer_id, "notes": item.notes, "decided_at": item.decided_at}

    @guarded
    def record_strategy_review(self, code: str, body: ReviewStrategy, actor: StaffActor, key: str) -> dict:
        request_hash = content_digest(body.model_dump(mode="json"))
        cmd_sk = f"CMD#REVIEW#{code}#{key}"
        pk = f"STRATEGY#{code}"

        def replay() -> dict | None:
            receipt = typed.get(CommandItem, owner_pk(actor.actor_id), cmd_sk)
            if receipt is None:
                return None
            if receipt.request_hash != request_hash:
                raise fail(409, "SOCRATIC_IDEMPOTENCY_CONFLICT", "This idempotency key was used with different input.")
            return self._review_dto(typed.require(StrategyReview, pk, f"REVIEW#{ddb.encode(receipt.created_at)}#{receipt.review_id}"))

        if (done := replay()):
            return done
        if self._strategy(code) is None:
            raise fail(404, "SOCRATIC_STRATEGY_NOT_FOUND", "Strategy not found.")
        review_id, now = ddb.uuid7(), ddb.now_iso()
        review = StrategyReview(PK=pk, SK=f"REVIEW#{now}#{review_id}", review_id=review_id, strategy_code=code,
                                decision=body.decision, reviewer_id=actor.actor_id, notes=body.notes, decided_at=now)
        head = ddb.Update(CTX, pk, "REVIEW_HEAD",
                          "SET #t = :t, #rid = :rid, #ld = :ld, #da = :now, #upd = :now, #ver = if_not_exists(#ver, :zero) + :one",
                          names={"#t": "type", "#rid": "review_id", "#ld": "latest_decision", "#da": "decided_at",
                                 "#upd": "updated_at", "#ver": "version"},
                          values={":t": "REVIEW_HEAD", ":rid": review_id, ":ld": body.decision, ":now": now, ":zero": 0, ":one": 1},
                          label="review_head")
        ops = [self._receipt(actor, cmd_sk, "REVIEW", key, request_hash, now, review_id=review_id),
               typed.tx_put(review, ddb.NOT_EXISTS), head,
               ddb.Check(CTX, pk, "STRATEGY", ddb.EXISTS, SocraticConflict(404, "SOCRATIC_STRATEGY_NOT_FOUND", "Strategy not found.")),
               audit_op(audit_entry(actor, "SOCRATIC_STRATEGY_REVIEWED", "SOCRATIC_STRATEGY", code, key=key,
                                    after={"decision": body.decision, "review_id": review_id}))]
        try:
            ddb.transact(ops, token=tx_token(actor.actor_id, "REVIEW", code, key, body.decision))
        except ReplayRace:
            if (done := replay()):
                return done
            raise
        return self._review_dto(review)
