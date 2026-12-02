"""Recommendations on DynamoDB (design C3 §4.5): AI / policy / instructor-NL proposals, auto-apply, and retryable decisions.

An accepted recommendation and the command it triggers commit in ONE transaction (the REC update rides in the command's
transaction), so a recommendation is never marked accepted for a command that was rejected. A rejected ACCEPT keeps the
recommendation PROPOSED with ``attempt_count`` / ``last_error`` and the next attempt uses a fresh command id
``rec:<rid>:<n>`` (LIV-F02), except a stale version, which stales it.
"""
from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import uuid4

from mathbank_rest import live_runtime as lr
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import ConditionFailed
from mathbank_rest.stores.live import core
from mathbank_rest.stores.live.commands import Ctx
from mathbank_rest.stores.live.core import Ev, Plan, cond, spk, upd


class RecommendationsMixin:
    @staticmethod
    def _rec_item(sid: str, rid: str, source: str, action: dict, rationale: str, based_on: int, status: str, at: dt.datetime,
                  decided_by: str | None = None) -> M.RecItem:
        decided = status != "PROPOSED"
        return M.RecItem.from_item(ddb.encode_item({
            "PK": spk(sid), "SK": f"REC#{rid}", "type": "REC", "live_session_id": sid, "recommendation_id": rid, "source": source,
            "action": core.jsonable(action), "rationale": rationale, "based_on_version": int(based_on), "status": status,
            "created_at": at, "version": 1, "attempt_count": 0, "decided_by": decided_by if decided else None,
            "decided_at": at if decided else None}))

    def list_recommendations(self, sid: str, status: str | None = None) -> list[dict]:
        recs = core.parse(core.partition(spk(sid), "REC#"))
        recs = [r for r in recs if not status or r.status == status]
        recs.sort(key=lambda r: r.created_at, reverse=True)
        return core.jsonable([{"recommendation_id": str(r.recommendation_id), "source": r.source, "action": r.resolve("action"),
                               "rationale": r.resolve("rationale"), "based_on_version": r.based_on_version, "status": r.status,
                               "decided_by": r.decided_by, "decided_at": r.decided_at, "created_at": r.created_at,
                               "attempt_count": r.attempt_count, "last_error": r.last_error} for r in recs[:100]])

    def propose_ai_action(self, sid: str, action: dict, rationale: str, based_on_version: int, source: str = "AI_TUTOR",
                          participant_id: str | None = None) -> dict:
        """Agents propose; this either auto-applies (AI_ACTIVE, unlocked, fresh, allow-listed) or queues."""
        command = (action.get("command_type") or "").upper()
        if command not in lr.CONTROL_COMMANDS:
            raise LiveError(422, "UNKNOWN_ACTION", f"{command} is not a session action")
        rid, action = str(uuid4()), {**action, "command_type": command}
        for attempt in range(core.MAX_ATTEMPTS):
            meta, seq, rows = core.load_head(sid)
            at = core.now()
            if command == "EXTEND" and meta.hard_limit:
                raise LiveError(409, "HARD_LIMIT", "the AI can never extend past a hard time limit")
            if int(based_on_version) != meta.state_version:
                typed.put_new(self._rec_item(sid, rid, source, action, rationale, based_on_version, "STALE", at, "system"))
                return {"recommendation_id": rid, "status": "STALE", "applied": False, "session_version": meta.state_version}
            ctx = Ctx(sid, meta, seq, rows, "AI_TUTOR", None, command, rid, None, at)
            if command in lr.AUTO_APPLY and self._ai_in_control(ctx, participant_id):
                return self._auto_apply(sid, rid, source, action, rationale, based_on_version, meta.state_version, at)
            plan = Plan([Ev("recommendation.proposed", {"recommendation_id": rid, "source": source, "action": action,
                                                        "rationale": rationale}, "SYSTEM", None, "INSTRUCTOR")],
                        ops=[typed.tx_put(self._rec_item(sid, rid, source, action, rationale, based_on_version, "PROPOSED", at),
                                          ddb.NOT_EXISTS)])
            try:
                core.commit(meta, seq, plan, at=at)
                return {"recommendation_id": rid, "status": "PROPOSED", "applied": False}
            except core.RETRYABLE:
                core.sleep_jitter(attempt)
        raise LiveError(503, "LIVE_CONTENTION", "the session is busy; retry")

    def _auto_apply(self, sid: str, rid: str, source: str, action: dict, rationale: str, based_on: int, version: int,
                    at: dt.datetime) -> dict:
        accepted = self._rec_item(sid, rid, source, action, rationale, based_on, "ACCEPTED", at, "policy:auto")
        result = self._execute(sid, action["command_type"], "INSTRUCTOR", f"auto:{source.lower()}", f"rec:{rid}", version,
                               action.get("payload") or {}, trusted=True, on_accept=[typed.tx_put(accepted, ddb.NOT_EXISTS)])
        ok = result["status"] == "ACCEPTED"
        if not ok:
            typed.put_new(self._rec_item(sid, rid, source, action, rationale, based_on, "REJECTED", at, "policy:auto"))
        return {"recommendation_id": rid, "status": "ACCEPTED" if ok else "REJECTED", "applied": ok, "result": result}

    def decide_recommendation(self, sid: str, rid: str, decision: str, actor: str, expected_session_version: int | None) -> dict:
        rec = typed.get(M.RecItem, spk(sid), f"REC#{rid}", consistent=True) if "#" not in rid else None
        if rec is None:
            raise LiveError(404, "RECOMMENDATION_NOT_FOUND", "recommendation not found")
        if rec.status != "PROPOSED":
            raise LiveError(409, "RECOMMENDATION_DECIDED", f"recommendation is {rec.status}")
        decided = LiveError(409, "RECOMMENDATION_DECIDED", "recommendation was decided concurrently")
        where = cond("#status = :p AND #attempt_count = :a", p="PROPOSED", a=rec.attempt_count)
        if decision.upper() == "REJECT":
            ddb.transact([upd(rec.PK, rec.SK, {"status": "REJECTED", "decided_by": actor, "decided_at": core.now()}, where=where,
                              conflict=decided)])
            return {"recommendation_id": rid, "status": "REJECTED"}
        action, attempt = rec.resolve("action") or {}, rec.attempt_count + 1
        accept = upd(rec.PK, rec.SK, {"status": "ACCEPTED", "decided_by": actor, "decided_at": core.now()}, where=where, conflict=decided)
        result = self._execute(sid, action.get("command_type", ""), "INSTRUCTOR", actor, f"rec:{rid}:{attempt}",
                               expected_session_version, action.get("payload") or {}, trusted=True, on_accept=[accept])
        if result["status"] == "ACCEPTED":
            return {"recommendation_id": rid, "status": "ACCEPTED", "result": result}
        code = result["error"]["code"]
        changes: dict[str, Any] = {"attempt_count": attempt, "last_error": code}
        stale = code == "STALE_VERSION"
        if stale:
            changes.update({"status": "STALE", "decided_by": "system", "decided_at": core.now()})
        try:
            ddb.transact([upd(rec.PK, rec.SK, changes, where=where)])
        except ConditionFailed:
            pass
        return {"recommendation_id": rid, "status": "STALE" if stale else "PROPOSED", "result": result}

    def instructor_nl(self, sid: str, message: str, actor: str, auto_apply: bool = False,
                      expected_session_version: int | None = None) -> dict:
        meta, seq, _ = core.load_head(sid)
        actions = lr.compile_instructor_command(message, core.session_view(meta, seq))
        if not actions:
            return {"understood": False, "actions": [],
                    "message": "Try: next, back, pause, extend 5 minutes, skip topic 3, open poll \"Q? A) .. B) ..\", "
                               "show power of a point, reveal results, take over, lock agent."}
        out = []
        for i, action in enumerate(actions):
            rid = str(uuid4())
            typed.put_new(self._rec_item(sid, rid, "INSTRUCTOR_NL", action, message[:500], meta.state_version, "PROPOSED", core.now()))
            if auto_apply:
                out.append(self.decide_recommendation(sid, rid, "ACCEPT", actor, expected_session_version if i == 0 else None))
            else:
                out.append({"recommendation_id": rid, "status": "PROPOSED", "action": action})
        return {"understood": True, "actions": out}
