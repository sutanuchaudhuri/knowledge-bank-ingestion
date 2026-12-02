"""Activities on DynamoDB: inline definitions (ACTDEF), runs (ACT), responses (RESP / RESPHIST) and the aggregate
(design C3 §4.2 OPEN/CLOSE/REVEAL/RESPONSE, §4.7).

The answer key lives in ``ACT.answer_key`` (a server-only snapshot taken when the activity opens) and is never copied into an
event, the stage projection or a learner response. Grading happens here, from that snapshot, through ``activity_scoring``.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any
from uuid import uuid4

from mathbank_rest import activity_scoring as scoring
from mathbank_rest import live_runtime as lr
from mathbank_rest import stores, widgets
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.live import core
from mathbank_rest.stores.live.commands import Ctx
from mathbank_rest.stores.live.core import CTX, Plan, cond, spk, upd

CHOICE_TYPES = ("MCQ", "MULTISELECT", "LIVE_POLL", "CONFIDENCE_CHECK")
LIVE_SOURCES = ("INSTRUCTOR_CREATED", "LIVE_AGENT_CREATED")
NOT_LIVE_MESSAGE = "static, precompiled and corpus-derived activities are authored with POST /v1/admin/activities"


def _iso(t) -> str:
    return ddb.encode(t)


class ActivitiesMixin:
    # ------------------------------------------------------------------ definitions
    def create_activity_definition(self, body: dict, actor: str) -> dict:
        defn, put = self._inline_definition(body, "AI_TUTOR" if actor.startswith("agent:") else "INSTRUCTOR", actor, None)
        ddb.transact([put])
        return core.jsonable({"activity_id": defn["activity_id"], "activity_type": defn["activity_type"], "prompt": defn["prompt"],
                              "options": defn["options"], "correctness_policy": defn["policy"]})

    def _inline_definition(self, body: dict, actor_type: str, actor: str, sid: str | None) -> tuple[dict, ddb.TxOp]:
        """Validate a caller-supplied definition and build its ACTDEF put. Provenance is server-chosen (ACT-F04)."""
        options = body.get("options") or []
        activity_type = body.get("activity_type") or "LIVE_POLL"
        if body.get("activity_type") and body["activity_type"] not in lr.ACTIVITY_TYPES:
            raise LiveError(422, "ACTIVITY_INVALID", f"activity_type must be one of {', '.join(lr.ACTIVITY_TYPES)}")
        if activity_type in CHOICE_TYPES and len(options) < 2:
            raise LiveError(422, "ACTIVITY_INVALID", "choice activities need at least two options")
        mode = body.get("persistence_mode") or "SESSION"
        if mode not in ("SESSION", "EPHEMERAL") or body.get("source_type") in ("PRECOMPILED", "CORPUS_DERIVED"):
            raise LiveError(422, "ACTIVITY_INVALID", NOT_LIVE_MESSAGE)
        for o in options:
            problems: list[str] = []
            widgets._walk(o, "option", problems)
            if problems:
                raise LiveError(422, "ACTIVITY_INVALID", "unsafe option content", {"errors": problems})
        if not str(body.get("prompt") or "").strip():
            raise LiveError(422, "ACTIVITY_INVALID", "prompt required")
        policy = body.get("correctness_policy") or {}
        activity_id, created = str(uuid4()), core.now()
        ttl = ddb.epoch_after(1) if mode == "EPHEMERAL" else (ddb.epoch_after(30) if sid is None else None)
        item = M.ActdefItem.from_item(ddb.encode_item({
            "PK": f"ACTDEF#{activity_id}", "SK": "META", "type": "ACTDEF", "activity_id": activity_id, "activity_type": activity_type,
            "prompt": body["prompt"], "options": options, "correctness_policy": policy,
            "estimated_seconds": int(body.get("estimated_seconds") or 60),
            "source_type": "LIVE_AGENT_CREATED" if actor_type == "AI_TUTOR" else "INSTRUCTOR_CREATED", "persistence_mode": mode,
            "created_by": actor, "created_at": created, "version": 1, "live_session_id": sid, "target_skill": body.get("target_skill"),
            "source_lineage": body.get("source_lineage") or None, "ttl": ttl}))
        defn = {"activity_id": activity_id, "activity_type": activity_type, "prompt": body["prompt"], "options": options,
                "policy": policy, "estimated_seconds": item.estimated_seconds, "source": "SESSION"}
        return defn, typed.tx_put(item, ddb.NOT_EXISTS)

    def _resolve_definition(self, activity_id: str) -> dict | None:
        """Session definition (ACTDEF) first, then the published bank through the content store (answer key included)."""
        if "#" in activity_id:
            return None
        item = typed.get(M.ActdefItem, f"ACTDEF#{activity_id}", "META", consistent=True)
        if item is not None:
            return {"activity_id": str(item.activity_id), "activity_type": item.activity_type, "prompt": item.resolve("prompt"),
                    "options": item.resolve("options") or [], "policy": item.resolve("correctness_policy") or {},
                    "estimated_seconds": item.estimated_seconds, "source": "SESSION"}
        published = self._content("get_activity_definition", activity_id)
        if published is None:
            return None
        key = self._content("get_activity_key", activity_id) or {}
        return {"activity_id": str(published["activity_id"]), "activity_type": published["activity_type"],
                "prompt": published["prompt"], "options": published.get("options") or [],
                "policy": key.get("correctness_policy") or {}, "estimated_seconds": published.get("estimated_seconds") or 60,
                "source": "CONTENT"}

    @staticmethod
    def _content(method: str, *args: Any) -> Any:
        """A ContentStore call. The DynamoDB content store takes no connection; a PostgreSQL one (mixed flags, local dev) does."""
        content = stores.get_store("content")
        if getattr(content, "backend", "dynamodb") == "postgres":
            from mathbank_rest.db.postgres import engine

            with engine.connect() as conn:
                return getattr(content, method)(conn, *args)
        return getattr(content, method)(None, *args)

    # ------------------------------------------------------------------ open / close / reveal
    def _open_activity(self, ctx: Ctx, payload: dict) -> Plan:
        ops: list[ddb.TxOp] = []
        if payload.get("activity_id"):
            defn = self._resolve_definition(str(payload["activity_id"]))
            if defn is None:
                raise LiveError(404, "ACTIVITY_DEFINITION_NOT_FOUND", "activity definition not found")
        else:
            defn, put = self._inline_definition(payload.get("definition") or {}, ctx.actor_type, ctx.actor_id or "instructor", ctx.sid)
            ops.append(put)
        aid, at = str(uuid4()), ctx.at
        seconds = int(payload.get("seconds") or defn["estimated_seconds"] or 60)
        public = {"activity_type": defn["activity_type"], "prompt": defn["prompt"], "options": defn["options"]}
        digest = hashlib.sha256(json.dumps({**public, "activity_id": defn["activity_id"], "correctness_policy": defn["policy"],
                                            "estimated_seconds": defn["estimated_seconds"]}, sort_keys=True, default=str).encode()).hexdigest()
        stage = {"activity_instance_id": aid, "activity_id": defn["activity_id"], **public, "status": "OPEN"}
        act = M.ActItem.from_item(ddb.encode_item({
            "PK": spk(ctx.sid), "SK": f"ACT#{aid}", "type": "ACT", "live_session_id": ctx.sid, "activity_instance_id": aid,
            "activity_id": defn["activity_id"], "definition_source": defn["source"], "definition_sha256": digest, "public": public,
            "answer_key": defn["policy"] or None, "status": "OPEN", "anonymous": bool(payload.get("anonymous", True)),
            "opened_by": ctx.actor_id or "instructor", "opened_at": at, "closes_at": at + dt.timedelta(seconds=seconds),
            "estimated_seconds": defn["estimated_seconds"], "version": 1}))
        ops.append(typed.tx_put(act, ddb.NOT_EXISTS))
        previous = ctx.meta.open_activity_instance_id
        if previous:
            old = ctx.get(M.ActItem, f"ACT#{previous}")
            if old is not None and old.status == "OPEN":
                ops.append(upd(old.PK, old.SK, {"status": "CLOSED", "closed_at": at}, where=cond("#status = :open", open="OPEN")))
        return Plan([ctx.ev("activity.opened", stage)], ops=ops, bump=True,
                    meta_set={"open_activity_instance_id": aid, "stage_activity": stage})

    def _activity_run(self, ctx: Ctx, payload: dict) -> tuple[str, M.ActItem]:
        current = (ctx.s["stage"].get("activity") or {})
        iid = payload.get("activity_instance_id") or current.get("activity_instance_id")
        if not iid:
            raise LiveError(409, "NO_OPEN_ACTIVITY", "no activity is on stage")
        act = ctx.get(M.ActItem, f"ACT#{iid}") if "#" not in str(iid) else None
        if act is None:
            raise LiveError(404, "ACTIVITY_NOT_FOUND", "activity instance not found")
        return str(iid), act

    def _responses_of(self, sid: str, iid: str) -> list[M.RespItem]:
        return [r for r in core.parse(core.partition(spk(sid), f"ACT#{iid}#RESP#"))]

    def _close_activity(self, ctx: Ctx, payload: dict, reveal: bool) -> Plan:
        iid, act = self._activity_run(ctx, payload)
        if act.status == "REVEALED":
            raise LiveError(409, "ACTIVITY_REVEALED", "a revealed activity is final")
        if not reveal and act.status != "OPEN":
            raise LiveError(409, "ACTIVITY_CLOSED", "this activity is already closed")
        status, at = ("REVEALED" if reveal else "CLOSED"), ctx.at
        agg = core.aggregate_of(act, self._responses_of(ctx.sid, iid), status)
        changes: dict[str, Any] = {"status": status}
        if act.status == "OPEN":
            changes["closed_at"] = at
        if reveal:
            changes["revealed_at"] = at
        plan = Plan(ops=[upd(act.PK, act.SK, changes, where=cond("#status IN (:o, :c)", o="OPEN", c="CLOSED"))], bump=True)
        result: dict[str, Any] = {"activity_instance_id": iid, "status": status}
        stage = ctx.s["stage"].get("activity") or {}
        if stage.get("activity_instance_id") == iid:
            plan.meta_set["stage_activity"] = {**stage, "status": status}
        if ctx.meta.open_activity_instance_id and str(ctx.meta.open_activity_instance_id) == iid:
            plan.meta_remove.append("open_activity_instance_id")
        if reveal:
            spec = widgets.poll_result_spec(agg["prompt"], agg, agg.get("correct_option"), iid)
            wspec_ops, stored = self._wspec_ops(spec, "PRECOMPILED", "system", ctx.sid, "STUDENT", at)
            wid = f"poll-{iid[:8]}"
            plan.ops += wspec_ops + self._widget_put_ops(ctx, wid, stored["widget_spec_id"], stored["spec"], "WSPEC")
            result.update({"aggregate": agg, "widget_instance_id": wid, "spec": stored["spec"]})
        elif agg.get("recommended_branch"):
            rec_id = str(uuid4())
            action = {"command_type": "SELECT_BRANCH", "payload": {"branch": agg["recommended_branch"], "activity_instance_id": iid}}
            plan.ops.append(typed.tx_put(M.RecItem.from_item(ddb.encode_item({
                "PK": spk(ctx.sid), "SK": f"REC#{rec_id}", "type": "REC", "live_session_id": ctx.sid, "recommendation_id": rec_id,
                "source": "POLL_BRANCH", "action": action, "rationale": f"{round(100 * agg['correct_rate'])}% correct → {agg['recommended_branch']}",
                "based_on_version": ctx.meta.state_version + 1, "status": "PROPOSED", "created_at": at, "version": 1,
                "attempt_count": 0})), ddb.NOT_EXISTS))
        plan.events.append(ctx.ev("activity.revealed" if reveal else "activity.closed", result))
        return plan

    # ------------------------------------------------------------------ responses
    def _submit_response(self, ctx: Ctx, payload: dict) -> Plan:
        iid, act = self._activity_run(ctx, payload)
        at = ctx.at
        if act.status != "OPEN" or (act.closes_at is not None and act.closes_at < at):
            raise LiveError(409, "ACTIVITY_CLOSED", "this activity is no longer accepting responses")
        public = act.resolve("public") or {}
        pid = ctx.actor_id or ""
        is_correct = scoring.grade_live_response(public.get("options") or [], act.resolve("answer_key"), payload)
        confidence = int(payload["confidence"]) if payload.get("confidence") else None
        response = {k: v for k, v in (("option", payload.get("option")), ("text", payload.get("text"))) if v is not None}
        sk = f"ACT#{iid}#RESP#{pid}"
        previous = ctx.get(M.RespItem, sk)
        raw = {"PK": spk(ctx.sid), "SK": sk, "type": "RESP", "live_session_id": ctx.sid, "activity_instance_id": iid,
               "response_id": str(previous.response_id) if previous else str(uuid4()), "participant_id": pid, "response": response,
               "confidence": confidence, "is_correct": is_correct, "client_command_id": ctx.ccid, "submitted_at": at,
               "attempt_no": previous.attempt_no + 1 if previous else 1, "version": (previous.version or 1) + 1 if previous else 1}
        if pid.startswith("student:"):
            raw["GSI1PK"], raw["GSI1SK"] = f"STUDENT#{pid[8:]}", f"LIVERESP#{_iso(at)}#{iid}"
        new = M.RespItem.from_item(ddb.encode_item(raw))
        plan = Plan(require_open=True)
        plan.ops.append(ddb.Check(CTX, act.PK, act.SK, ddb.Cond("#status = :o AND (attribute_not_exists(#closes_at) OR #closes_at >= :now)",
                                                                {"#status": "status", "#closes_at": "closes_at"},
                                                                {":o": "OPEN", ":now": at}),
                                  LiveError(409, "ACTIVITY_CLOSED", "this activity is no longer accepting responses")))
        others = [r for r in self._responses_of(ctx.sid, iid) if r.participant_id != pid]
        if previous is not None:
            plan.ops.append(typed.tx_put(M.RespHistItem.from_item(ddb.encode_item({
                "PK": spk(ctx.sid), "SK": f"ACT#{iid}#RHIST#{pid}#{previous.attempt_no:04d}", "type": "RESPHIST",
                "live_session_id": ctx.sid, "activity_instance_id": iid, "participant_id": pid, "attempt_no": previous.attempt_no,
                "submitted_at": previous.submitted_at, "superseded_at": at, "response": previous.resolve("response"),
                "is_correct": previous.is_correct, "confidence": previous.confidence,
                "client_command_id": previous.client_command_id})), ddb.NOT_EXISTS))
            plan.ops.append(typed.tx_put(new, core.cond("#version = :pv", pv=previous.version or 1)))
        else:
            plan.ops.append(typed.tx_put(new, ddb.NOT_EXISTS))
        accepted = ctx.ev("activity.response.accepted", {"activity_instance_id": iid, "accepted": True}, "STUDENT", pid)
        agg = core.aggregate_of(act, [*others, new])
        plan.events += [accepted, ctx.ev("activity.aggregate.updated", agg, "INSTRUCTOR", system=True, primary=accepted)]
        return plan

    # ------------------------------------------------------------------ reads
    def _act(self, sid: str, iid: str) -> M.ActItem:
        act = typed.get(M.ActItem, spk(sid), f"ACT#{iid}", consistent=True) if "#" not in iid else None
        if act is None:
            raise LiveError(404, "ACTIVITY_NOT_FOUND", "activity instance not found")
        return act

    def get_activity_aggregate(self, sid: str, instance_id: str) -> dict:
        """The aggregate of a run of THIS session (the key carries the session id, so another session's run is a 404)."""
        return core.jsonable(core.aggregate_of(self._act(sid, instance_id), self._responses_of(sid, instance_id)))

    def list_session_activities(self, sid: str) -> list[dict]:
        items = core.parse(core.partition(spk(sid), "ACT#"))
        counts: dict[str, int] = {}
        for r in items:
            if r.type == "RESP":
                counts[str(r.activity_instance_id)] = counts.get(str(r.activity_instance_id), 0) + 1
        runs = []
        for a in (i for i in items if i.type == "ACT"):
            public = a.resolve("public") or {}
            runs.append({"activity_instance_id": str(a.activity_instance_id), "activity_id": str(a.activity_id),
                         "activity_type": public.get("activity_type"), "prompt": public.get("prompt"), "status": a.status,
                         "anonymous": a.anonymous, "opened_by": a.opened_by, "opened_at": a.opened_at, "closes_at": a.closes_at,
                         "closed_at": a.closed_at, "revealed_at": a.revealed_at,
                         "response_count": counts.get(str(a.activity_instance_id), 0)})
        return core.jsonable(sorted(runs, key=lambda r: r["opened_at"], reverse=True))

    def list_activity_responses(self, sid: str, instance_id: str) -> list[dict]:
        """Raw responses for the instructor. An anonymous run reports ``anonymous-<n>`` instead of the participant id."""
        act = self._act(sid, instance_id)
        rows = sorted(self._responses_of(sid, instance_id), key=lambda r: r.submitted_at)
        return core.jsonable([{"participant_id": f"anonymous-{i + 1}" if act.anonymous else r.participant_id,
                               "response": r.resolve("response"), "confidence": r.confidence, "is_correct": r.is_correct,
                               "attempt_no": r.attempt_no, "submitted_at": r.submitted_at} for i, r in enumerate(rows)])
