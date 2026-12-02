"""``media`` store on DynamoDB (``mb-media``), requirement 70 C4 and requirement 71 WP8.

Everything of one learner's submissions lives in the learner's partition ``STUDENT#<sid>``:

* ``SUBMISSION#<id>``                       head, the compare-and-swap root (``version``); GSI1 learner list, GSI2 status triage
* ``SUBMISSION#<id>#ASSET#<aid>``           uploaded object descriptor (bytes stay in the private object store)
* ``SUBMISSION#<id>#TX#<pad8 v>``           immutable transcription version: steps, evidence links, cumulative regions
* ``SUBMISSION#<id>#APPROVAL#<pad8 av>``    immutable approval; ``...#UNIQUE#approved_tv#<pad8 tv>`` makes approval idempotent
* ``SUBMISSION#<id>#ASMT#<pad8 tv>#<pad8 run>``  immutable assessment run (all per-step assessments of one call)
* ``SUBMISSION#<id>#EVT#<pad12 last_seq>``  immutable event block of one command
* ``SUBMISSION#<id>`` / ``REF`` (own partition) and ``LATTEMPT#<attempt>`` / ``REF``: owner pointers

Every command is one transaction that updates the head under ``version = :seen`` and appends one event block, so the
event sequence is gap-free and two writers cannot both win; a lost race re-reads and either retries (an event-only bump) or
fails with ``TRANSCRIPTION_VERSION_CONFLICT``. Approval writes the learner outcome in ``mb-learner`` in the same transaction.
A student's partition key comes from the authenticated id, so another student's submission id is simply not found (404).
Nothing here scans, and an object key never leaves this module.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import uuid
from typing import Any

from mathbank_rest import object_store
from mathbank_rest.models.manual.media import (
    MediaApproval,
    MediaAsmtrun,
    MediaAsset,
    MediaAudit,
    MediaEvent,
    MediaEvtblock,
    MediaLattemptref,
    MediaSubmission,
    MediaSubref,
    MediaTranscript,
    MediaTxapproved,
)
from mathbank_rest.models.manual.wp8_projections import MediaSubmissionRow
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import ConditionFailed
from mathbank_rest.stores.media.errors import MediaError

LOG = logging.getLogger("mathbank_rest.stores.media")

CTX = "media"
PROCESSING = ("TRANSCRIBING", "ALIGNING", "CRITIQUING")
STATUSES = ("RECEIVED", "MEDIA_NORMALIZED", "TRANSCRIBING", "TRANSCRIPTION_READY", "STUDENT_REVIEWING", "APPROVED",
            "ALIGNING", "CRITIQUING", "VISUAL_GROUNDING", "READY", "FAILED")
MAX_ORIGINALS = 10
REGION_GEOMETRY = ("media_asset_id", "page_number", "x_norm", "y_norm", "width_norm", "height_norm", "start_ms", "end_ms",
                   "region_type", "reading_order", "confidence")
EVENT_CAP = 500
DELETE_CHUNK = 90                       # transaction limit 100 minus the head, pointers and audit
RETRIES = 4


class _Retry(ConditionFailed):
    """The head (or a sequence-keyed item) moved between our read and our write: reload and rebuild."""


def _pad(n: int, width: int) -> str:
    return str(int(n)).zfill(width)


def _sk(sid: Any, *parts: Any) -> str:
    return "#".join([f"SUBMISSION#{sid}", *map(str, parts)])


def _enc(v: Any) -> Any:
    return ddb.encode(v)


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return float(a) == float(b)
    return str(a) == str(b)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _bucket() -> str:
    try:
        return object_store._config()["MATHBANK_OBJECT_BUCKET"] or "mathbank-runtime"
    except Exception:  # noqa: BLE001
        return "mathbank-runtime"


def _actor_name(actor: dict) -> str:
    return str(actor.get("actor_id") or actor.get("student_id") or "admin")


def _head_dict(h: MediaSubmission) -> dict:
    return {"submission_id": str(h.submission_id), "student_id": str(h.student_id), "problem_id": str(h.problem_id),
            "status": h.status, "transcription_version": h.transcription_version, "approved_version": h.approved_version,
            "last_sequence": h.last_sequence, "error_code": h.error_code, "created_at": _enc(h.created_at),
            "updated_at": _enc(h.updated_at or h.created_at)}


def _asset_dict(a: MediaAsset) -> dict:
    return {"media_asset_id": str(a.media_asset_id), "submission_id": str(a.submission_id), "role": a.role,
            "parent_asset_id": None if a.parent_asset_id is None else str(a.parent_asset_id), "asset_type": a.asset_type,
            "mime_type": a.mime_type, "sha256": a.sha256, "size_bytes": a.size_bytes, "page_count": a.page_count,
            "duration_ms": a.duration_ms, "timestamp_ms": a.timestamp_ms,
            "purged_at": None if a.purged_at is None else _enc(a.purged_at)}


def _approval_dict(a: MediaApproval) -> dict:
    return {"submission_id": str(a.submission_id), "approved_version": a.approved_version,
            "transcription_version": a.transcription_version, "learner_attempt_id": str(a.learner_attempt_id),
            "student_edit_summary": a.resolve("student_edit_summary"), "approved_at": _enc(a.approved_at)}


def _event_dict(sid: Any, e: MediaEvent) -> dict:
    return {"submission_id": str(sid), "sequence": e.sequence, "event_type": e.event_type,
            "transcription_version": e.transcription_version, "approved_attempt_version": e.approved_version,
            "approved_version": e.approved_version, "payload": e.payload, "created_at": _enc(e.created_at)}


def _all(model: Any, pk: str, prefix: str, *, forward: bool = True, cap: int = 2000) -> list:
    out: list = []
    token = None
    while True:
        page = typed.query(model, pk, sk_begins=prefix, forward=forward, limit=200, next_token=token)
        out += page.items
        token = page.next_token
        if token is None or len(out) >= cap:
            return out


class DynamoDBMediaStore:
    backend = "dynamodb"

    # ------------------------------------------------------------------ ownership and heads

    def _owner_pk(self, sid: Any, actor: dict) -> str:
        if actor["role"] != "ADMIN":
            return ddb.student_pk(actor["student_id"])
        ref = typed.get(MediaSubref, f"SUBMISSION#{sid}", "REF")
        if ref is None:
            raise MediaError(404, "SUBMISSION_NOT_FOUND")
        return ref.owner_pk

    def _head(self, sid: Any, actor: dict, expected: int | None = None) -> MediaSubmission:
        head = typed.get(MediaSubmission, self._owner_pk(sid, actor), f"SUBMISSION#{sid}")
        if head is None:
            raise MediaError(404, "SUBMISSION_NOT_FOUND")
        if expected is not None and head.transcription_version != expected:
            raise MediaError(409, "TRANSCRIPTION_VERSION_CONFLICT")
        return head

    def _head_op(self, head: MediaSubmission, *, status: str | None = None, transcription_version: int | None = None,
                 approved_version: int | None = None, events: int = 0, originals: int = 0, error_code: str | None = None,
                 clear_error: bool = False, guards: tuple[tuple[str, dict, dict], ...] = ()) -> ddb.TxOp:
        """Head update under ``version = :seen`` (the compare-and-swap) with extra attribute guards."""
        names = {"#ver": "version", "#upd": "updated_at", "#ls": "last_sequence"}
        values: dict[str, Any] = {":seen": head.version, ":one": 1, ":now": ddb.now_iso(), ":ls": head.last_sequence + events}
        sets = ["#ver = #ver + :one", "#upd = :now", "#ls = :ls"]
        guard = ["#ver = :seen"]
        if status is not None:
            names["#st"], names["#g2"] = "status", "GSI2PK"
            values[":st"], values[":g2"] = status, f"SUBMISSIONS#{status}"
            sets += ["#st = :st", "#g2 = :g2"]
        if transcription_version is not None:
            names["#tv"], values[":tv"] = "transcription_version", transcription_version
            sets.append("#tv = :tv")
        if approved_version is not None:
            names["#av"], values[":av"] = "approved_version", approved_version
            sets.append("#av = :av")
        if originals:
            names["#oc"], values[":oc"] = "active_original_count", originals
            sets.append("#oc = #oc + :oc")
        if error_code is not None:
            names["#ec"], values[":ec"] = "error_code", error_code
            sets.append("#ec = :ec")
        expr = "SET " + ", ".join(sets)
        if clear_error:
            names["#ec"] = "error_code"
            expr += " REMOVE #ec"
        for g_expr, g_names, g_values in guards:
            guard.append(g_expr)
            names.update(g_names)
            values.update(g_values)
        return ddb.Update(CTX, head.PK, head.SK, expr, names=names, values=values, cond=ddb.Cond(" AND ".join(guard)),
                          conflict=_Retry("submission changed concurrently", op="head"), label="head")

    @staticmethod
    def _tv_guard(expected: int) -> tuple[str, dict, dict]:
        return "#gtv = :gtv", {"#gtv": "transcription_version"}, {":gtv": expected}

    @staticmethod
    def _event_block(head: MediaSubmission, events: list[tuple[str, dict]], *, transcription_version: int,
                     approved_version: int) -> ddb.TxOp:
        now = dt.datetime.now(dt.UTC)
        first = head.last_sequence + 1
        block = MediaEvtblock(
            PK=head.PK, SK=_sk(head.submission_id, "EVT", _pad(head.last_sequence + len(events), 12)), submission_id=head.submission_id,
            first_seq=first, last_seq=head.last_sequence + len(events),
            events=[MediaEvent(sequence=first + i, event_type=name, transcription_version=transcription_version,
                               approved_version=approved_version, payload=payload, created_at=now)
                    for i, (name, payload) in enumerate(events)])
        return typed.tx_put(block, ddb.NOT_EXISTS, _Retry("event sequence taken", op="event"), "event")

    def _command(self, sid: Any, actor: dict, expected: int | None, build) -> Any:
        """Load the head (ownership, expected version), let ``build(head)`` return ``(ops, result)`` and commit. A concurrent
        writer makes the commit fail on the head: reload, which re-checks the expected version, and rebuild."""
        for _ in range(RETRIES):
            head = self._head(sid, actor, expected)
            ops, result = build(head)
            if not ops:
                return result
            try:
                ddb.transact(ops)
                return result
            except _Retry:
                continue
        raise MediaError(409, "SUBMISSION_BUSY")

    # ------------------------------------------------------------------ reads

    def _assets(self, head: MediaSubmission) -> list[MediaAsset]:
        rows = _all(MediaAsset, head.PK, _sk(head.submission_id, "ASSET", ""))
        return sorted(rows, key=lambda a: (a.created_at, str(a.media_asset_id)))

    def _latest_transcript(self, head: MediaSubmission) -> MediaTranscript | None:
        page = typed.query(MediaTranscript, head.PK, sk_begins=_sk(head.submission_id, "TX", ""), forward=False, limit=1)
        return page.items[0] if page.items else None

    def _transcript(self, head: MediaSubmission, version: int) -> MediaTranscript | None:
        return typed.get(MediaTranscript, head.PK, _sk(head.submission_id, "TX", _pad(version, 8)))

    @staticmethod
    def _steps(tx: MediaTranscript | None) -> list[dict]:
        if tx is None:
            return []
        steps = [s.model_dump(mode="json") for s in tx.resolve("steps") or []]
        for s in steps:
            s["evidence_ids"] = sorted(map(str, s["evidence_ids"]))
            s["submission_id"], s["version"] = str(tx.submission_id), tx.version
        return sorted(steps, key=lambda s: s["ordinal"])

    @staticmethod
    def _regions(tx: MediaTranscript | None) -> dict[str, dict]:
        return {} if tx is None else {str(r.region_id): r.model_dump(mode="json") for r in tx.resolve("regions") or []}

    def _assessment_runs(self, head: MediaSubmission, tv: int | None = None) -> list[MediaAsmtrun]:
        prefix = _sk(head.submission_id, "ASMT", "" if tv is None else _pad(tv, 8) + "#")
        return _all(MediaAsmtrun, head.PK, prefix)

    @staticmethod
    def _flatten(runs: list[MediaAsmtrun]) -> list[dict]:
        out = []
        for run in runs:
            for a in run.resolve("assessments") or []:
                d = a.model_dump(mode="json")
                d.update(submission_id=str(run.submission_id), transcription_version=run.transcription_version,
                         approved_version=run.approved_version, source=run.source, actor_id=run.actor_id)
                out.append(d)
        return sorted(out, key=lambda d: (d["created_at"], d["assessment_version"]))

    def _events(self, head: MediaSubmission, after: int) -> list[dict]:
        prefix = _sk(head.submission_id, "EVT", "")
        out: list[dict] = []
        token = None
        while len(out) < EVENT_CAP:
            page = typed.query(MediaEvtblock, head.PK, sk_between=(prefix + _pad(after, 12), prefix + "~"), limit=50, next_token=token)
            for block in page.items:
                out += [_event_dict(head.submission_id, e) for e in block.resolve("events") or [] if e.sequence > after]
            token = page.next_token
            if token is None:
                break
        return sorted(out, key=lambda e: e["sequence"])[:EVENT_CAP]

    def _snapshot(self, head: MediaSubmission, actor: dict) -> dict:
        sid = head.submission_id
        row = _head_dict(head)
        row["assets"] = [{**_asset_dict(a), "content_url": f"/v1/attempt-media/submissions/{sid}/assets/{a.media_asset_id}/content"}
                         for a in self._assets(head)]
        latest = self._latest_transcript(head)
        regions = []
        for r in self._regions(latest).values():
            regions.append({**r, "submission_id": str(sid), "transcription_version": r["first_version"]})
        row["regions"] = sorted(regions, key=lambda r: (r["reading_order"], r["region_id"]))
        row["steps"] = self._steps(latest if latest is not None and latest.version == head.transcription_version else None)
        approvals = sorted(_all(MediaApproval, head.PK, _sk(sid, "APPROVAL", "")), key=lambda a: a.approved_version)
        row["approvals"] = [_approval_dict(a) for a in approvals]
        history = self._flatten(self._assessment_runs(head))
        current: dict[str, dict] = {}
        for a in history:
            if a["transcription_version"] == head.transcription_version:
                current[a["step_id"]] = a
        row["assessments"] = list(current.values())
        row["assessment_history"] = history if actor["role"] == "ADMIN" else []
        row["events"] = self._events(head, 0)
        return row

    def list_submissions(self, actor: dict, limit: int, offset: int) -> dict:
        want = offset + limit + 1
        if actor["role"] != "ADMIN":
            rows: list[MediaSubmissionRow] = []
            token = None
            while len(rows) < want:
                page = typed.query(MediaSubmissionRow, f"STUDENT#{actor['student_id']}#SUBMISSIONS", index="GSI1", forward=False,
                                   limit=min(200, want - len(rows)), next_token=token)
                rows += page.items
                token = page.next_token
                if token is None:
                    break
        else:
            rows = []
            for status in STATUSES:
                rows += typed.query(MediaSubmissionRow, f"SUBMISSIONS#{status}", index="GSI2", forward=False,
                                    limit=min(200, want)).items
            rows.sort(key=lambda r: (r.created_at, str(r.submission_id)), reverse=True)
        page_rows = rows[offset:offset + limit]
        return {"items": [{"submission_id": str(r.submission_id), "problem_id": str(r.problem_id), "status": r.status,
                           "transcription_version": r.transcription_version, "approved_version": r.approved_version,
                           "canonical_code": r.canonical_code, "created_at": _enc(r.created_at)} for r in page_rows],
                "has_more": len(rows) > offset + limit}

    def get_submission(self, sid: Any, actor: dict) -> dict:
        return self._snapshot(self._head(sid, actor), actor)

    def get_submission_head(self, sid: Any, actor: dict, expected: int | None = None) -> dict:
        return _head_dict(self._head(sid, actor, expected))

    def list_events(self, sid: Any, actor: dict, after: int) -> list[dict]:
        return self._events(self._head(sid, actor), after)

    def get_asset(self, sid: Any, aid: Any, actor: dict) -> dict:
        head = self._head(sid, actor)
        asset = typed.get(MediaAsset, head.PK, _sk(sid, "ASSET", aid))
        if asset is None:
            raise MediaError(404, "ASSET_NOT_FOUND")
        if asset.purged_at is not None:
            raise MediaError(410, "RAW_MEDIA_PURGED")
        return {**_asset_dict(asset), "object_key": asset.object_key, "bucket": asset.bucket}

    def _approved(self, aid: Any, actor: dict):
        ref = typed.get(MediaLattemptref, f"LATTEMPT#{aid}", "REF")
        if ref is None:
            raise MediaError(404, "APPROVED_ATTEMPT_NOT_FOUND")
        if actor["role"] != "ADMIN" and ref.owner_pk != ddb.student_pk(actor["student_id"]):
            raise MediaError(404, "SUBMISSION_NOT_FOUND")
        approval = typed.require(MediaApproval, ref.owner_pk, _sk(ref.submission_id, "APPROVAL", _pad(ref.approved_version, 8)))
        return ref, approval

    def get_approved_steps(self, aid: Any, actor: dict) -> dict:
        ref, approval = self._approved(aid, actor)
        tx = typed.get(MediaTranscript, ref.owner_pk, _sk(ref.submission_id, "TX", _pad(ref.transcription_version, 8)))
        steps = [{**s, "approved_version": ref.approved_version, "learner_attempt_id": str(aid)} for s in self._steps(tx)]
        return {"approval": _approval_dict(approval), "steps": steps}

    def get_approved_assessment(self, aid: Any, step_id: Any, actor: dict) -> dict:
        ref, _ = self._approved(aid, actor)
        runs = _all(MediaAsmtrun, ref.owner_pk, _sk(ref.submission_id, "ASMT", _pad(ref.transcription_version, 8) + "#"), cap=200)
        best = None
        for a in self._flatten([r for r in runs if r.approved_version == ref.approved_version]):
            if a["step_id"] == str(step_id) and (best is None or a["assessment_version"] >= best["assessment_version"]):
                best = a
        if best is None:
            raise MediaError(404, "ASSESSMENT_NOT_AVAILABLE")
        return best

    # ------------------------------------------------------------------ content lookups

    def _problem(self, ref: str):
        from mathbank_rest.models.ddb.content import ContentProblem

        item = typed.get(ContentProblem, f"PROBLEM#{ref}", "META", consistent=False)
        if item is None:
            try:
                uuid.UUID(ref)
            except ValueError:
                return None
            page = typed.query(ContentProblem, f"PID#{ref}", index="GSI1", limit=1)
            item = page.items[0] if page.items else None
        return item if item is not None and item.visibility == "ACTIVE" else None

    def _dag(self, problem_id: Any) -> dict:
        from mathbank_rest import stores

        return stores.get_store("content").get_solution_dag(problem_id=str(problem_id))

    def get_canonical_context(self, problem_id: Any) -> dict:
        from mathbank_rest.models.ddb.content import ContentProblem

        dag = self._dag(problem_id)
        statement = None
        if dag.get("problem_code"):
            problem = typed.get(ContentProblem, f"PROBLEM#{dag['problem_code']}", "META", consistent=False)
            statement = None if problem is None else problem.resolve("statement_text")
        keys = ("solution_step_id", "step_text", "step_type", "concept_node_id", "skill_node_id")
        return {"statement": statement, "steps": [{k: s.get(k) for k in keys} for s in dag["steps"][:100]],
                "dependencies": [{k: d.get(k) for k in ("from_step_id", "to_step_id", "relationship_type", "logical_dependency")}
                                 for d in dag["dependencies"] if d.get("review_status") == "REVIEWED"]}

    # ------------------------------------------------------------------ commands

    def create_submission(self, actor: dict, problem_ref: str) -> dict:
        problem = self._problem(problem_ref)
        if problem is None:
            raise MediaError(404, "PROBLEM_NOT_FOUND")
        sid, now = uuid.uuid4(), dt.datetime.now(dt.UTC)
        pk = ddb.student_pk(actor["student_id"])
        created = _enc(now)
        head = MediaSubmission(
            PK=pk, SK=f"SUBMISSION#{sid}", version=1, GSI1PK=f"{pk}#SUBMISSIONS", GSI1SK=f"{created}#{sid}",
            GSI2PK="SUBMISSIONS#RECEIVED", GSI2SK=f"{created}#{sid}", active_original_count=0, approved_version=0,
            canonical_code=problem.canonical_code, created_at=now, last_sequence=0, problem_id=problem.problem_id,
            status="RECEIVED", student_id=uuid.UUID(str(actor["student_id"])), submission_id=sid, transcription_version=1)
        ref = MediaSubref(PK=f"SUBMISSION#{sid}", SK="REF", owner_pk=pk, student_id=uuid.UUID(str(actor["student_id"])))
        ddb.transact([typed.tx_put(head, ddb.NOT_EXISTS, label="submission"), typed.tx_put(ref, ddb.NOT_EXISTS, label="submission ref")])
        return self._snapshot(head, actor)

    def add_asset(self, sid: Any, actor: dict, expected: int, info: dict, stored: dict) -> dict:
        def build(head: MediaSubmission):
            if head.active_original_count >= MAX_ORIGINALS:
                raise MediaError(422, "ASSET_COUNT_LIMIT")
            now = dt.datetime.now(dt.UTC)
            aid, version = uuid.uuid4(), head.transcription_version + 1
            asset = MediaAsset(
                PK=head.PK, SK=_sk(sid, "ASSET", aid), media_asset_id=aid, submission_id=head.submission_id, role="ORIGINAL",
                asset_type=info["asset_type"], bucket=_bucket(), object_key=stored["object_key"], mime_type=info["mime_type"],
                sha256=stored["sha256"], size_bytes=stored["size_bytes"], page_count=info.get("page_count"),
                duration_ms=info.get("duration_ms"), retention_class="PRIVATE", created_at=now)
            ops = [self._head_op(head, status="MEDIA_NORMALIZED", transcription_version=version, events=1, originals=1,
                                 clear_error=True, guards=(self._tv_guard(expected),
                                                           ("#oc < :cap", {"#oc": "active_original_count"}, {":cap": MAX_ORIGINALS}))),
                   typed.tx_put(asset, ddb.NOT_EXISTS, label="asset"),
                   self._event_block(head, [("attempt.upload.accepted", {"media_asset_id": str(aid)})],
                                     transcription_version=version, approved_version=head.approved_version)]
            return ops, {"media_asset_id": aid, "transcription_version": version}

        return self._command(sid, actor, expected, build)

    def begin_processing(self, sid: Any, actor: dict, expected: int, analysis: bool = False) -> dict:
        def build(head: MediaSubmission):
            if analysis and typed.get(MediaTxapproved, head.PK, _sk(sid, "UNIQUE", "approved_tv", _pad(expected, 8))) is None:
                raise MediaError(409, "APPROVE_CURRENT_TRANSCRIPTION_FIRST")
            if head.status in PROCESSING:
                raise MediaError(409, "PROCESSING_ALREADY_RUNNING")
            name = "attempt.analysis.started" if analysis else "attempt.transcription.started"
            ops = [self._head_op(head, status="ALIGNING" if analysis else "TRANSCRIBING", events=1, clear_error=True,
                                 guards=(self._tv_guard(expected), ("NOT (#gst IN (:p1, :p2, :p3))", {"#gst": "status"},
                                                                     dict(zip((":p1", ":p2", ":p3"), PROCESSING, strict=True))))),
                   self._event_block(head, [(name, {})], transcription_version=head.transcription_version,
                                     approved_version=head.approved_version)]
            return ops, None

        self._command(sid, actor, expected, build)
        return self._snapshot(self._head(sid, actor), actor)

    def add_keyframe(self, sid: Any, actor: dict, expected: int, info: dict, stored: dict, parent: str, timestamp: int) -> dict:
        def build(head: MediaSubmission):
            aid = uuid.uuid4()
            asset = MediaAsset(
                PK=head.PK, SK=_sk(sid, "ASSET", aid), media_asset_id=aid, submission_id=head.submission_id, role="KEYFRAME",
                parent_asset_id=uuid.UUID(str(parent)), asset_type=info["asset_type"], bucket=_bucket(),
                object_key=stored["object_key"], mime_type=info["mime_type"], sha256=stored["sha256"], size_bytes=stored["size_bytes"],
                page_count=info.get("page_count"), duration_ms=info.get("duration_ms"), timestamp_ms=timestamp,
                retention_class="PRIVATE", created_at=dt.datetime.now(dt.UTC))
            check = ddb.Check(CTX, head.PK, head.SK, ddb.Cond("#tv = :tv", {"#tv": "transcription_version"}, {":tv": expected}),
                              MediaError(409, "TRANSCRIPTION_VERSION_CONFLICT"), "head")
            return [check, typed.tx_put(asset, ddb.NOT_EXISTS, label="keyframe")], _asset_dict(asset)

        return self._command(sid, actor, expected, build)

    def record_progress(self, sid: Any, actor: dict, expected: int, payload: dict) -> None:
        def build(head: MediaSubmission):
            ops = [self._head_op(head, events=1, guards=(self._tv_guard(expected),)),
                   self._event_block(head, [("attempt.transcription.progress", payload)],
                                     transcription_version=head.transcription_version, approved_version=head.approved_version)]
            return ops, None

        self._command(sid, actor, expected, build)

    def record_failure(self, sid: Any, actor: dict, expected: int, code: str) -> None:
        def build(head: MediaSubmission):
            if head.transcription_version != expected:
                return [], None
            ops = [self._head_op(head, status="FAILED", error_code=code, events=1, guards=(self._tv_guard(expected),)),
                   self._event_block(head, [("attempt.processing.failed", {"code": code})],
                                     transcription_version=head.transcription_version, approved_version=head.approved_version)]
            return ops, None

        self._command(sid, actor, None, build)

    def _validate_links(self, head: MediaSubmission, transcript, previous: dict[str, dict], version: int) -> dict[str, dict]:
        """The cumulative region set of the new version, after the evidence rules of ``attempt_media.validate_links``."""
        assets = {str(a.media_asset_id): a for a in self._assets(head)}
        regions = dict(previous)
        for region in transcript.regions or []:
            data = region.model_dump(mode="json")
            asset = assets.get(str(region.media_asset_id))
            if asset is None or asset.purged_at is not None:
                raise MediaError(422, "EVIDENCE_ASSET_UNAVAILABLE")
            if region.page_number is not None:
                if asset.asset_type not in ("IMAGE", "PDF") or region.page_number > (asset.page_count or 1):
                    raise MediaError(422, "EVIDENCE_PAGE_INVALID")
            elif asset.asset_type not in ("AUDIO", "VIDEO") or region.end_ms > (asset.duration_ms or 0):
                raise MediaError(422, "EVIDENCE_INTERVAL_INVALID")
            old = regions.get(str(region.region_id))
            if old is None:
                regions[str(region.region_id)] = {**data, "first_version": version}
            elif any(not _same(old.get(k), data.get(k)) for k in REGION_GEOMETRY):
                raise MediaError(409, "EVIDENCE_IMMUTABLE_CREATE_NEW_REGION")
        for step in transcript.steps:
            if any(str(e) not in regions for e in step.evidence_ids):
                raise MediaError(422, "UNKNOWN_EVIDENCE")
            if any(assets[regions[str(e)]["media_asset_id"]].purged_at is not None for e in step.evidence_ids):
                raise MediaError(422, "EVIDENCE_ASSET_UNAVAILABLE")
        return regions

    def save_transcript(self, sid: Any, actor: dict, transcript: Any, *, machine: Any = None, profile: str | None = None) -> dict:
        expected = transcript.expected_version

        def build(head: MediaSubmission):
            version = head.transcription_version + 1
            previous = self._regions(self._latest_transcript(head))
            regions = self._validate_links(head, transcript, previous, version)
            steps = [s.model_dump(mode="json") for s in transcript.steps]
            region_list = sorted(regions.values(), key=lambda r: (r["reading_order"], r["region_id"]))
            body = {"steps": steps, "regions": region_list}
            kwargs: dict[str, Any] = {"machine_output": machine} if machine is not None else {}
            tx = MediaTranscript(
                PK=head.PK, SK=_sk(sid, "TX", _pad(version, 8)), version=version, body_sha256=_digest(body),
                created_at=dt.datetime.now(dt.UTC), model_profile=profile if machine is not None else None,
                source="MACHINE" if machine is not None else "STUDENT", submission_id=head.submission_id, steps=steps,
                regions=region_list, **kwargs)
            status = "TRANSCRIPTION_READY" if machine is not None else "STUDENT_REVIEWING"
            ops = [self._head_op(head, status=status, transcription_version=version, events=1, clear_error=True,
                                 guards=(self._tv_guard(expected),)),
                   typed.tx_put(tx, ddb.NOT_EXISTS, _Retry("transcription version taken", op="transcript"), "transcript"),
                   self._event_block(head, [("attempt.transcription.ready", {})], transcription_version=version,
                                     approved_version=head.approved_version)]
            return ops, None

        self._command(sid, actor, expected, build)
        return self._snapshot(self._head(sid, actor), actor)

    def approve(self, sid: Any, actor: dict, expected: int) -> dict:
        from mathbank_rest.stores.learner.outcomes import OutcomesDynamoDB
        from mathbank_rest.stores.learner.uow import LearnerUnitOfWork

        if actor["role"] != "STUDENT":
            self._head(sid, actor, expected)
            raise MediaError(403, "STUDENT_APPROVAL_REQUIRED")

        def build(head: MediaSubmission):
            if head.status == "TRANSCRIBING":
                raise MediaError(409, "WAIT_FOR_TRANSCRIPTION_OR_EDIT_FIRST")
            sentinel = typed.get(MediaTxapproved, head.PK, _sk(sid, "UNIQUE", "approved_tv", _pad(expected, 8)))
            if sentinel is not None:
                return [], _approval_dict(typed.require(MediaApproval, head.PK, _sk(sid, "APPROVAL", _pad(sentinel.approved_version, 8))))
            steps = self._steps(self._transcript(head, expected))
            if not steps:
                raise MediaError(422, "NO_STEPS_TO_APPROVE")
            now, attempt_id, av = dt.datetime.now(dt.UTC), uuid.uuid4(), head.approved_version + 1
            uow = LearnerUnitOfWork(head.student_id)
            OutcomesDynamoDB().stage_outcome(
                uow, problem_id=head.problem_id, attempt_id=attempt_id, attempted_at=now, is_correct=None,
                submitted_answer="\n".join(s["latex_text"] or s["plain_text"] for s in steps), time_spent_seconds=None,
                hint_count=0, source="multimodal_approved", difficulty_band=None, tags={})
            approval = MediaApproval(
                PK=head.PK, SK=_sk(sid, "APPROVAL", _pad(av, 8)), approved_at=now, approved_version=av, learner_attempt_id=attempt_id,
                student_edit_summary="Explicit student approval of the reviewed evidence-linked transcription",
                submission_id=head.submission_id, transcription_version=expected)
            uow.add(self._head_op(head, status="APPROVED", approved_version=av, events=1,
                                  guards=(self._tv_guard(expected), ("#gst <> :gst", {"#gst": "status"}, {":gst": "TRANSCRIBING"}))))
            uow.add(typed.tx_put(approval, ddb.NOT_EXISTS, _Retry("approval taken", op="approval"), "approval"))
            uow.add(typed.tx_put(MediaTxapproved(PK=head.PK, SK=_sk(sid, "UNIQUE", "approved_tv", _pad(expected, 8)),
                                                 approved_version=av, submission_id=head.submission_id),
                                 ddb.NOT_EXISTS, _Retry("approval sentinel taken", op="sentinel"), "approved sentinel"))
            uow.add(typed.tx_put(MediaLattemptref(PK=f"LATTEMPT#{attempt_id}", SK="REF", approved_version=av, owner_pk=head.PK,
                                                  submission_id=head.submission_id, transcription_version=expected),
                                 ddb.NOT_EXISTS, label="attempt pointer"))
            uow.add(self._event_block(head, [("attempt.approved", {})], transcription_version=expected, approved_version=av))
            return uow.ops(), _approval_dict(approval)

        return self._command(sid, actor, expected, build)

    def save_assessments(self, sid: Any, actor: dict, expected: int, assessments: list, source: str = "AI") -> dict:
        instructor = source != "AI"

        def build(head: MediaSubmission):
            if typed.get(MediaTxapproved, head.PK, _sk(sid, "UNIQUE", "approved_tv", _pad(expected, 8))) is None:
                raise MediaError(409, "APPROVE_CURRENT_TRANSCRIPTION_FIRST")
            steps = {s["step_id"]: s for s in self._steps(self._transcript(head, expected))}
            if source == "AI" and {str(a.step_id) for a in assessments} != set(steps):
                raise MediaError(422, "ASSESSMENT_STEP_INVENTORY_MISMATCH")
            if len({a.step_id for a in assessments}) != len(assessments):
                raise MediaError(422, "DUPLICATE_ASSESSMENT")
            canonical = {s["solution_step_id"] for s in self._dag(head.problem_id)["steps"]} if any(
                a.canonical_solution_step_id for a in assessments) else set()
            runs = self._assessment_runs(head, expected)
            history = self._flatten(runs)
            now, number, new = dt.datetime.now(dt.UTC), len(runs) + 1, []
            for a in assessments:
                step = steps.get(str(a.step_id))
                if step is None or not set(map(str, a.evidence_ids)).issubset(step["evidence_ids"]):
                    raise MediaError(422, "ASSESSMENT_EVIDENCE_MISMATCH")
                if source == "AI" and step["confidence"] < 0.7 and a.correctness != "UNCERTAIN":
                    raise MediaError(422, "LOW_CONFIDENCE_REQUIRES_UNCERTAIN")
                if a.canonical_solution_step_id and a.canonical_solution_step_id not in canonical:
                    raise MediaError(422, "ALIGNMENT_OUTSIDE_PROBLEM")
                prior = [h for h in history if h["step_id"] == str(a.step_id)]
                if source == "AI" and any(h["source"] == "INSTRUCTOR" for h in prior):
                    continue                                    # retries cannot overwrite instructor decisions
                d = a.model_dump(mode="json")
                d.update(assessment_id=str(uuid.uuid4()), assessment_version=1 + max((h["assessment_version"] for h in prior), default=0),
                         model_profile="multimodal-v1", created_at=now)
                new.append(d)
            ops: list[ddb.TxOp] = []
            events: list[tuple[str, dict]] = [("attempt.step.assessed", {"step_id": d["step_id"], "assessment_version": d["assessment_version"]})
                                              for d in new]
            events += [("attempt.visual.ready", {}), ("attempt.analysis.complete", {})]
            if new:
                run = MediaAsmtrun(
                    PK=head.PK, SK=_sk(sid, "ASMT", _pad(expected, 8), _pad(number, 8)), actor_id=_actor_name(actor) if instructor
                    else str(actor.get("student_id") or "instructor"), actor_type="STAFF" if instructor else "SYSTEM",
                    approved_version=head.approved_version, assessments=new, created_at=now, run=number, source=source,
                    submission_id=head.submission_id, transcription_version=expected)
                ops.append(typed.tx_put(run, ddb.NOT_EXISTS, _Retry("assessment run taken", op="assessment"), "assessment run"))
            ops.insert(0, self._head_op(head, status="READY", events=len(events), clear_error=True, guards=(self._tv_guard(expected),)))
            ops.append(self._event_block(head, events, transcription_version=expected, approved_version=head.approved_version))
            if instructor:
                ops.append(self._audit(actor, "OVERRIDE_ASSESSMENT", f"{sid}", after=[d["step_id"] for d in new]))
            return ops, None

        self._command(sid, actor, expected, build)
        return self._snapshot(self._head(sid, actor), actor)

    @staticmethod
    def _audit(actor: dict, action: str, target: str, *, before: Any = None, after: Any = None) -> ddb.TxOp:
        now = ddb.now_iso()
        item = MediaAudit(PK=f"AUDIT#MEDIA#{now[:4]}{now[5:7]}", SK=f"{now}#{uuid.uuid4()}", action=action, actor=_actor_name(actor),
                          target=target, before_sha256=None if before is None else _digest(before),
                          after_sha256=None if after is None else _digest(after))
        return typed.tx_put(item, ddb.NOT_EXISTS, label="audit")

    def purge_asset(self, sid: Any, aid: Any, actor: dict) -> dict:
        def build(head: MediaSubmission):
            assets = self._assets(head)
            target = next((a for a in assets if str(a.media_asset_id) == str(aid)), None)
            if target is None:
                raise MediaError(404, "ASSET_NOT_FOUND")
            if target.purged_at is not None:
                raise MediaError(410, "RAW_MEDIA_PURGED")
            if head.status in PROCESSING:
                raise MediaError(409, "WAIT_FOR_PROCESSING_BEFORE_PURGE")
            doomed = [a for a in assets if a.purged_at is None and (str(a.media_asset_id) == str(aid) or str(a.parent_asset_id) == str(aid))]
            for a in doomed:
                object_store.delete_object(a.object_key)
            now = ddb.now_iso()
            ops = [ddb.Update(CTX, a.PK, a.SK, "SET #p = :now", names={"#p": "purged_at"}, values={":now": now},
                              cond=ddb.Cond("attribute_not_exists(#p)"), conflict=_Retry("asset already purged", op="asset"), label="purge")
                   for a in doomed]
            originals = -sum(1 for a in doomed if a.role == "ORIGINAL")
            ops.append(self._head_op(head, events=1, originals=originals,
                                     guards=(("NOT (#gst IN (:p1, :p2, :p3))", {"#gst": "status"},
                                              dict(zip((":p1", ":p2", ":p3"), PROCESSING, strict=True))),)))
            ops.append(self._event_block(head, [("attempt.media.purged", {"media_asset_id": str(aid)})],
                                         transcription_version=head.transcription_version, approved_version=head.approved_version))
            if len(ops) > DELETE_CHUNK + 5:
                raise MediaError(422, "TOO_MANY_DERIVED_ASSETS")
            return ops, {"purged": True, "approved_attempt_preserved": True}

        return self._command(sid, actor, None, build)

    def withdraw_submission(self, sid: Any, actor: dict) -> dict:
        head = self._head(sid, actor)
        if head.status in PROCESSING:
            raise MediaError(409, "WAIT_FOR_PROCESSING_BEFORE_WITHDRAW")
        items = typed.query(CTX, head.PK, sk_begins=f"SUBMISSION#{sid}", limit=200)
        every = list(items.items)
        token = items.next_token
        while token:
            nxt = typed.query(CTX, head.PK, sk_begins=f"SUBMISSION#{sid}", limit=200, next_token=token)
            every += nxt.items
            token = nxt.next_token
        s3 = ddb.client("s3")
        for it in every:
            if isinstance(it, MediaAsset) and it.purged_at is None:
                object_store.delete_object(it.object_key)
            for attr in it.OFFLOADED:
                ref = it.ref(attr)
                if ref is not None:
                    s3.delete_object(Bucket=ref.bucket, Key=ref.key)
        pointers = [(f"LATTEMPT#{it.learner_attempt_id}", "REF") for it in every if isinstance(it, MediaApproval)]
        children = [(it.PK, it.SK) for it in every if it.SK != head.SK]
        for i in range(0, len(children), DELETE_CHUNK):
            ddb.transact([ddb.Delete(CTX, pk, sk) for pk, sk in children[i:i + DELETE_CHUNK]])
        ops = [ddb.Delete(CTX, pk, sk) for pk, sk in pointers]
        ops.append(ddb.Delete(CTX, f"SUBMISSION#{sid}", "REF"))
        ops.append(self._audit(actor, "WITHDRAW_SUBMISSION", str(sid), before={"status": head.status}))
        ops.append(ddb.Delete(CTX, head.PK, head.SK, ddb.version_is(head.version), MediaError(409, "SUBMISSION_BUSY"), "head"))
        ddb.transact(ops)
        return {"withdrawn": True, "approved_attempt_preserved": True}
