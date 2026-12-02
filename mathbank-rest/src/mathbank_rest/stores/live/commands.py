"""Command pipeline of the DynamoDB live store (design C3 §4.2): receipt lookup -> authorise -> pure transition -> commit.

``_dispatch`` loads what a transition needs through ``Ctx`` and returns a ``core.Plan`` (events, META changes, other items'
operations); it never writes. ``core.commit`` writes the plan, the SEQ compare-and-set, the events and the command receipt in
one transaction. A domain rejection writes no state, only a REJECTED receipt (no sequence consumed), so it is idempotent.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from mathbank_rest import live_runtime as lr
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import ConditionFailed
from mathbank_rest.stores.live import core
from mathbank_rest.stores.live.core import CTX, Ev, Plan, cond, spk, upd

NAVIGATION = {"START", "NEXT", "BACK", "PAUSE", "RESUME", "EXTEND", "SHORTEN", "SKIP", "FORCE_SCENE", "COMPLETE", "CANCEL"}
MAX_STALED = 40


class Ctx:
    """What a transition may read: the loaded head, the actor, and strongly consistent lazy lookups."""

    def __init__(self, sid: str, meta: M.SessionItem, seq: M.SeqItem, rows: dict, actor_type: str, actor_id: str | None,
                 command: str, ccid: str, correlation_id: str | None, at):
        self.sid, self.meta, self.seq, self.rows, self.at = sid, meta, seq, rows, at
        self.actor_type, self.actor_id, self.command, self.ccid = actor_type, actor_id, command, ccid
        self.correlation_id = correlation_id or ccid
        self.s = core.session_view(meta, seq)
        self._cache: dict[tuple[type, str], Any] = {}

    def get(self, model: type, sk: str, pk: str | None = None):
        key = (model, f"{pk or spk(self.sid)}|{sk}")
        if key not in self._cache:
            raw = self.rows.get((pk or spk(self.sid), sk))
            self._cache[key] = model.from_item(raw) if raw is not None else typed.get(model, pk or spk(self.sid), sk, consistent=True)
        return self._cache[key]

    def ev(self, name: str, payload: dict, audience: str = "SESSION", audience_id: str | None = None, *, system: bool = False,
           primary: Ev | None = None) -> Ev:
        return Ev(name, payload, "SYSTEM" if system else self.actor_type, None if system else self.actor_id, audience, audience_id,
                  self.correlation_id, primary.event_id if primary else self.ccid)


class CommandsMixin:
    # ------------------------------------------------------------------ public entry
    def execute_command(self, sid: str, command_type: str, actor_type: str, actor_id: str | None, client_command_id: str,
                        expected_session_version: int | None, payload: dict | None = None,
                        correlation_id: str | None = None) -> dict:
        return self._execute(sid, command_type, actor_type, actor_id, client_command_id, expected_session_version, payload,
                             correlation_id)

    def _execute(self, sid: str, command_type: str, actor_type: str, actor_id: str | None, ccid: str,
                 expected: int | None, payload: dict | None = None, correlation_id: str | None = None, *, trusted: bool = False,
                 on_accept: Sequence[ddb.TxOp] = ()) -> dict:
        command, payload = (command_type or "").upper(), payload or {}
        actor_key = actor_id or actor_type.lower()
        core.check_ids(actor_key, ccid)
        req_hash = ddb.request_hash({"command": command, "payload": payload, "expected_session_version": expected})
        for attempt in range(core.MAX_ATTEMPTS):
            receipt = typed.get(M.CmdItem, spk(sid), core.cmd_sk(actor_key, ccid), consistent=True)
            if receipt is not None:
                return self._replay(receipt, req_hash)
            if actor_type == "STUDENT":
                extra = [(spk(sid), f"PART#{actor_key}")]
            elif actor_type in lr.STAFF and not trusted and not core.is_service(actor_key):
                extra = [(spk(sid), f"STAFF#{actor_key}")]
            else:
                extra = []
            meta, seq, rows = core.load_head(sid, extra)
            at = core.now()
            ctx = Ctx(sid, meta, seq, rows, actor_type, actor_id, command, ccid, correlation_id, at)
            try:
                self._authorise(ctx, actor_key, trusted)
                self._check_version(ctx, expected)
                plan = self._dispatch(ctx, payload)
                if on_accept:                                  # the caller's update of an item wins over a transition's own
                    taken = {core.op_key(o) for o in on_accept}
                    plan.ops = [o for o in plan.ops if core.op_key(o) not in taken] + list(on_accept)
            except LiveError as exc:
                return self._reject(ctx, actor_key, exc, req_hash)

            def build(envs, version, last, plan=plan, ctx=ctx):
                return self._receipt(ctx, actor_key, req_hash, self._result(ctx, plan, envs, version, last))

            try:
                envs, version, last = core.commit(meta, seq, plan, receipt=build, at=at)
            except LiveError as exc:
                return self._reject(ctx, actor_key, exc, req_hash)
            except core.RETRYABLE:
                core.sleep_jitter(attempt)
                continue
            return core.jsonable(self._result(ctx, plan, envs, version, last))
        raise LiveError(503, "LIVE_CONTENTION", "the session is busy; retry with the same client_command_id")

    # ------------------------------------------------------------------ receipts
    @staticmethod
    def _result(ctx: Ctx, plan: Plan, envs: list[dict], version: int, last: int) -> dict:
        result = {"status": "ACCEPTED", "command_type": ctx.command, "client_command_id": ctx.ccid, "event": envs[0],
                  "session_version": version, "last_sequence": last}
        return {**result, **plan.result}

    @staticmethod
    def _receipt(ctx: Ctx, actor_key: str, req_hash: str, result: dict, status: str = "ACCEPTED") -> M.CmdItem:
        return M.CmdItem.from_item(ddb.encode_item({
            "PK": spk(ctx.sid), "SK": core.cmd_sk(actor_key, ctx.ccid), "type": "CMD", "live_session_id": ctx.sid,
            "actor_id": actor_key, "actor_type": ctx.actor_type, "client_command_id": ctx.ccid, "command_type": ctx.command,
            "status": status, "result": core.jsonable(result), "request_hash": req_hash, "created_at": ctx.at, "version": 1}))

    def _replay(self, receipt: M.CmdItem, req_hash: str) -> dict:
        if receipt.request_hash and receipt.request_hash != req_hash:
            raise LiveError(409, "IDEMPOTENCY_KEY_REUSED", "this client_command_id was already used for a different request")
        return {**(receipt.resolve("result") or {}), "duplicate": True}

    def _reject(self, ctx: Ctx, actor_key: str, exc: LiveError, req_hash: str) -> dict:
        result = {"status": "REJECTED", "command_type": ctx.command, "client_command_id": ctx.ccid,
                  "error": {"code": exc.code, "message": str(exc), "http_status": exc.status_code, **exc.details},
                  "session_version": ctx.meta.state_version}
        try:
            typed.put_new(self._receipt(ctx, actor_key, req_hash, result, "REJECTED"), conflict=ConditionFailed("receipt exists"))
        except ConditionFailed:
            existing = typed.get(M.CmdItem, spk(ctx.sid), core.cmd_sk(actor_key, ctx.ccid), consistent=True)
            if existing is not None:
                return self._replay(existing, req_hash)
        return core.jsonable(result)

    # ------------------------------------------------------------------ authorisation
    def _authorise(self, ctx: Ctx, actor_key: str, trusted: bool) -> None:
        command, kind = ctx.command, ctx.actor_type
        if kind in lr.STAFF:
            if command not in core.STAFF_COMMANDS:
                raise LiveError(403, "FORBIDDEN_COMMAND", f"{kind} cannot issue {command}")
            if not trusted and not core.is_service(actor_key) and ctx.rows.get((spk(ctx.sid), f"STAFF#{actor_key}")) is None:
                raise LiveError(403, "NOT_SESSION_STAFF", "you do not staff this live session")
            return
        if kind == "STUDENT":
            if command not in lr.STUDENT_COMMANDS:
                raise LiveError(403, "FORBIDDEN_COMMAND", "students may only respond, ask, request hints or interact")
            raw = ctx.rows.get((spk(ctx.sid), f"PART#{actor_key}"))
            part = M.PartItem.from_item(raw) if raw else None
            if part is None or part.role != "STUDENT" or part.removed_at is not None:
                raise LiveError(403, "NOT_A_PARTICIPANT", "join the session first")
            if ctx.meta.status not in core.OPEN_STATUSES:
                raise LiveError(409, "SESSION_NOT_ACTIVE", "session is not running")
            return
        if kind == "AI_TUTOR":
            if command not in lr.AI_COMMANDS:
                raise LiveError(403, "AI_PROPOSES_ONLY", "AI actions must go through recommendations")
            return
        raise LiveError(403, "FORBIDDEN_COMMAND", f"unknown actor {kind}")

    @staticmethod
    def _check_version(ctx: Ctx, expected: int | None) -> None:
        bound = ctx.actor_type != "STUDENT"
        if bound and expected is not None and int(expected) != ctx.meta.state_version:
            raise LiveError(409, "STALE_VERSION", "session changed since you last looked",
                            {"expected": expected, "current": ctx.meta.state_version})
        if bound and expected is None and ctx.actor_type == "AI_TUTOR":
            raise LiveError(409, "STALE_VERSION", "AI commands must carry expected_session_version")

    # ------------------------------------------------------------------ dispatch
    def _dispatch(self, ctx: Ctx, payload: dict) -> Plan:
        command, m = ctx.command, ctx.meta
        if command in NAVIGATION:
            return self._navigate(ctx, payload)
        if command == "SELECT_BRANCH":
            branch = (payload.get("branch") or "CONTINUE").upper()
            if branch == "CONTINUE" and m.current_topic_index + 1 < len(ctx.s["topics"]):
                plan = self._goto(ctx, m.current_topic_index + 1, "branch:CONTINUE")
                plan.events[0].payload["branch"] = branch
                return plan
            return Plan([ctx.ev("branch.selected", {"branch": branch, "activity_instance_id": payload.get("activity_instance_id")})],
                        bump=True)
        if command in ("LOCK_AGENT", "UNLOCK_AGENT"):
            locked = command == "LOCK_AGENT"
            plan = Plan([ctx.ev("agent.locked" if locked else "agent.unlocked", {})], meta_set={"agent_locked": locked}, bump=True)
            if locked:
                plan.ops += self._stale_ai_recommendations(ctx, "lock")[0]
            return plan
        if command == "TAKEOVER":
            return self._takeover(ctx, payload)
        if command == "RELEASE":
            return self._release(ctx, payload)
        if command == "SHOW_WIDGET":
            return self._show_widget(ctx, payload)
        if command == "UPDATE_WIDGET":
            return self._update_widget(ctx, payload)
        if command == "HIDE_WIDGET":
            return self._hide_widget(ctx, payload)
        if command == "OPEN_ACTIVITY":
            return self._open_activity(ctx, payload)
        if command in ("CLOSE_ACTIVITY", "REVEAL_ACTIVITY"):
            return self._close_activity(ctx, payload, command == "REVEAL_ACTIVITY")
        if command == "RESPONSE_SUBMIT":
            return self._submit_response(ctx, payload)
        if command == "INSTRUCTOR_MESSAGE":
            msg = (payload.get("text") or "").strip()
            if not msg:
                raise LiveError(422, "EMPTY_MESSAGE", "message text required")
            target = payload.get("participant_id")
            return Plan([ctx.ev("instructor.message", {"text": msg[:4000]}, "STUDENT" if target else "SESSION", target)])
        if command == "TUTOR_MESSAGE":
            target = payload.get("participant_id")
            if not self._ai_in_control(ctx, target):
                raise LiveError(409, "AI_NOT_IN_CONTROL", "the AI tutor is not in control of this scope")
            return Plan([ctx.ev("tutor.message", {"text": (payload.get("text") or "")[:6000],
                                                  "widget_suggestion": payload.get("widget_suggestion")},
                                "STUDENT" if target else "SESSION", target)])
        if command in ("HINT_REQUEST", "QUESTION_ASK", "MARK_CONFUSED", "WIDGET_INTERACT"):
            plan = Plan(require_open=True)
            if command == "MARK_CONFUSED":
                plan.ops.append(upd(spk(ctx.sid), f"PART#{ctx.actor_id}", {"confused": bool(payload.get("confused", True)),
                                                                          "last_seen_at": ctx.at}))
            names = {"HINT_REQUEST": "student.hint_requested", "QUESTION_ASK": "student.question",
                     "MARK_CONFUSED": "student.confused", "WIDGET_INTERACT": "student.widget_interaction"}
            body = {k: payload.get(k) for k in ("text", "widget_instance_id", "interaction", "confused") if k in payload}
            if "text" in body:
                body["text"] = str(body["text"])[:4000]
            plan.events.append(ctx.ev(names[command], body, "INSTRUCTOR"))
            return plan
        if command in ("SET_PARTICIPANT_GROUP", "REMOVE_PARTICIPANT"):
            return self._participant_admin(ctx, payload)
        raise LiveError(400, "UNKNOWN_COMMAND", f"unknown command {command}")

    # ------------------------------------------------------------------ navigation and time
    def _topicrun(self, ctx: Ctx, idx: int) -> M.TopicrunItem | None:
        return ctx.get(M.TopicrunItem, f"TOPICRUN#{int(idx):04d}")

    def _close_topic_op(self, ctx: Ctx, idx: int, status: str = "DONE") -> list[ddb.TxOp]:
        run = self._topicrun(ctx, idx)
        if run is None or run.status != "ACTIVE":
            return []
        m, at = ctx.meta, ctx.at
        actual = max(0, int((at - (run.started_at or at)).total_seconds()))
        active = actual
        if idx == m.current_topic_index and m.topic_started_at:
            active = max(0, int(((m.paused_at or at) - m.topic_started_at).total_seconds()))
        return [upd(spk(ctx.sid), f"TOPICRUN#{int(idx):04d}", {"status": status, "ended_at": at, "actual_seconds": actual,
                                                              "active_seconds": active}, where=cond("#status = :act", act="ACTIVE"))]

    def _enter_topic_op(self, ctx: Ctx, idx: int) -> list[ddb.TxOp]:
        if self._topicrun(ctx, idx) is None:
            return []
        return [upd(spk(ctx.sid), f"TOPICRUN#{int(idx):04d}", {"status": "ACTIVE"}, remove=["ended_at"],
                    if_absent={"started_at": ctx.at})]

    def _goto(self, ctx: Ctx, idx: int, reason: str, close_status: str = "DONE") -> Plan:
        topics = ctx.s["topics"]
        if not 0 <= idx < len(topics):
            raise LiveError(409, "NO_SUCH_TOPIC", f"topic index {idx} is outside 0..{len(topics) - 1}")
        plan = Plan([ctx.ev("scene.changed", {"topic_index": idx, "scene_index": 0, "topic": topics[idx], "reason": reason})],
                    meta_set={"current_topic_index": idx, "current_scene_index": 0, "topic_started_at": ctx.at}, bump=True)
        plan.ops += self._close_topic_op(ctx, ctx.meta.current_topic_index, close_status) + self._enter_topic_op(ctx, idx)
        return plan

    def _end_takeovers(self, ctx: Ctx) -> list[ddb.TxOp]:
        ops: list[ddb.TxOp] = []
        for raw in core.partition(spk(ctx.sid), "TAKEOVER_ACTIVE#"):
            ops.append(ddb.Delete(CTX, raw["PK"], raw["SK"], ddb.EXISTS))
            ops.append(upd(raw["PK"], f"TAKEOVER#{raw['takeover_id']}", {"ended_at": ctx.at},
                           where=cond("attribute_not_exists(#ended_at)")))
        return ops

    def _complete(self, ctx: Ctx, event: str = "session.completed", status: str = "COMPLETED") -> Plan:
        m, at = ctx.meta, ctx.at
        total = m.paused_total_seconds + (max(0, int((at - m.paused_at).total_seconds())) if m.paused_at else 0)
        stamp = "completed_at" if status == "COMPLETED" else "cancelled_at"
        plan = Plan([ctx.ev(event, {})], meta_set={"status": status, stamp: at, "paused_total_seconds": total},
                    meta_remove=["paused_at"] if m.paused_at else [], bump=True)
        plan.ops += self._close_topic_op(ctx, m.current_topic_index) + self._end_takeovers(ctx)
        return plan

    def _navigate(self, ctx: Ctx, payload: dict) -> Plan:
        command, m, at = ctx.command, ctx.meta, ctx.at
        topics, idx = ctx.s["topics"], m.current_topic_index
        if command == "START":
            if m.status != "SCHEDULED":
                raise LiveError(409, "ALREADY_STARTED", "session already started")
            plan = Plan([ctx.ev("session.started", {"topic_index": 0, "topic": topics[0] if topics else None})],
                        meta_set={"status": "ACTIVE", "started_at": at, "current_topic_index": 0, "current_scene_index": 0,
                                  "topic_started_at": at}, bump=True)
            plan.ops += self._enter_topic_op(ctx, 0)
            return plan
        if command == "CANCEL":
            if m.status in ("COMPLETED", "CANCELLED"):
                raise LiveError(409, "SESSION_ENDED", "session has ended")
            return self._complete(ctx, "session.cancelled", "CANCELLED")
        if m.status in ("COMPLETED", "CANCELLED"):
            raise LiveError(409, "SESSION_ENDED", "session has ended")
        if m.status == "SCHEDULED":
            raise LiveError(409, "NOT_STARTED", "start the session first")
        if command == "PAUSE":
            if m.status == "PAUSED":
                raise LiveError(409, "ALREADY_PAUSED", "session already paused")
            return Plan([ctx.ev("session.paused", {})], meta_set={"status": "PAUSED", "paused_at": at}, bump=True)
        if command == "RESUME":
            if m.status != "PAUSED":
                raise LiveError(409, "NOT_PAUSED", "session is not paused")
            gap = at - m.paused_at if m.paused_at else dt.timedelta(0)
            sets: dict[str, Any] = {"status": "ACTIVE", "paused_total_seconds": m.paused_total_seconds + max(0, int(gap.total_seconds()))}
            if m.topic_started_at:
                sets["topic_started_at"] = m.topic_started_at + gap
            return Plan([ctx.ev("session.resumed", {})], meta_set=sets, meta_remove=["paused_at"], bump=True)
        if command == "NEXT":
            if idx + 1 >= len(topics):
                raise LiveError(409, "LAST_TOPIC", "already on the last topic; use COMPLETE")
            return self._goto(ctx, idx + 1, "next")
        if command == "BACK":
            if idx == 0:
                raise LiveError(409, "FIRST_TOPIC", "already on the first topic")
            return self._goto(ctx, idx - 1, "back")
        if command == "FORCE_SCENE":
            target = int(payload.get("topic_index", idx))
            plan = self._goto(ctx, target, "forced") if target != idx else Plan(
                [ctx.ev("scene.changed", {"topic_index": idx, "topic": topics[idx]})], bump=True)
            scene = int(payload.get("scene_index") or 0)
            plan.meta_set["current_scene_index"] = scene
            plan.events[0].payload["scene_index"] = scene
            return plan
        if command == "SKIP":
            target = int(payload.get("topic_index", idx))
            if target == idx:
                if idx + 1 < len(topics):
                    plan = self._goto(ctx, idx + 1, "skipped", "SKIPPED")
                    plan.events[0].payload["skipped_topic_index"] = idx
                    return plan
                return self._complete(ctx)
            plan = Plan([ctx.ev("topic.skipped", {"topic_index": target})], bump=True)
            run = self._topicrun(ctx, target)
            if run is not None and run.status == "PENDING":
                plan.ops.append(upd(spk(ctx.sid), f"TOPICRUN#{target:04d}", {"status": "SKIPPED"}, where=cond("#status = :pend", pend="PENDING")))
            return plan
        if command in ("EXTEND", "SHORTEN"):
            seconds = int(payload.get("seconds") or 0)
            if seconds <= 0:
                raise LiveError(422, "INVALID_SECONDS", "seconds must be positive")
            delta = seconds if command == "EXTEND" else -seconds
            if m.course_limit_seconds + m.extension_seconds + delta <= 0:
                raise LiveError(422, "INVALID_SECONDS", "the time limit cannot be reduced to zero or below")
            return Plan([ctx.ev("time.adjusted", {"delta_seconds": delta, "extension_seconds": m.extension_seconds + delta})],
                        meta_set={"extension_seconds": m.extension_seconds + delta}, bump=True)
        if command == "COMPLETE":
            return self._complete(ctx)
        raise LiveError(400, "UNKNOWN_COMMAND", command)

    # ------------------------------------------------------------------ takeover and release
    def _ai_in_control(self, ctx: Ctx, participant_id: str | None) -> bool:
        if ctx.meta.control_mode != "AI_ACTIVE" or ctx.meta.agent_locked:
            return False
        if participant_id:
            p = ctx.get(M.PartItem, f"PART#{participant_id}") if "#" not in participant_id else None
            if p and p.control_mode != "AI_ACTIVE":
                return False
            if p and p.group_id and ddb.get_item(CTX, spk(ctx.sid), f"TAKEOVER_ACTIVE#GROUP#{p.group_id}"):
                return False
        return True

    @staticmethod
    def _scope(payload: dict) -> tuple[str, str]:
        scope = (payload.get("scope") or "SESSION").upper()
        if scope not in ("SESSION", "STUDENT", "GROUP"):
            raise LiveError(422, "INVALID_SCOPE", "scope must be SESSION, STUDENT or GROUP")
        scope_id = str(payload.get("scope_id") or "*") if scope != "SESSION" else "*"
        if "#" in scope_id:
            raise LiveError(422, "INVALID_SCOPE", "scope_id cannot contain '#'")
        return scope, scope_id

    def _group_parts(self, ctx: Ctx, group_id: str) -> list[M.PartItem]:
        return [p for p in core.parse(core.partition(spk(ctx.sid), "PART#")) if p.group_id == group_id and p.removed_at is None]

    def _stale_ai_recommendations(self, ctx: Ctx, reason: str) -> tuple[list[ddb.TxOp], int]:
        ops = []
        for rec in core.parse(core.partition(spk(ctx.sid), "REC#")):
            if rec.status == "PROPOSED" and rec.source == "AI_TUTOR" and len(ops) < MAX_STALED:
                ops.append(upd(rec.PK, rec.SK, {"status": "STALE", "decided_at": ctx.at, "decided_by": reason},
                               where=cond("#status = :prop", prop="PROPOSED")))
        return ops, len(ops)

    def _takeover(self, ctx: Ctx, payload: dict) -> Plan:
        scope, scope_id = self._scope(payload)
        actor = ctx.actor_id or "instructor"
        plan = Plan(bump=True)
        taken = f"{scope.lower()} is not under AI control"
        if scope == "SESSION":
            if ctx.meta.control_mode != "AI_ACTIVE":
                raise LiveError(409, "ALREADY_TAKEN_OVER", taken)
            plan.meta_set.update({"control_mode": "INSTRUCTOR_ACTIVE", "controller": actor})
        else:
            parts = ([p] if (p := ctx.get(M.PartItem, f"PART#{scope_id}")) else []) if scope == "STUDENT" \
                else self._group_parts(ctx, scope_id)
            parts = [p for p in parts if p.control_mode == "AI_ACTIVE" and p.removed_at is None]
            if not parts:
                raise LiveError(409, "ALREADY_TAKEN_OVER", taken)
            if len(parts) > MAX_STALED:
                raise LiveError(422, "GROUP_TOO_LARGE", f"a group takeover covers at most {MAX_STALED} participants")
            plan.ops += [upd(p.PK, p.SK, {"control_mode": "INSTRUCTOR_ACTIVE"}, where=cond("#control_mode = :ai", ai="AI_ACTIVE"))
                         for p in parts]
        packet = self._handoff(ctx.sid, ctx.s, scope, scope_id)
        takeover_id = str(uuid4())
        plan.ops.append(typed.tx_put(M.TakeoverItem.from_item(ddb.encode_item({
            "PK": spk(ctx.sid), "SK": f"TAKEOVER#{takeover_id}", "type": "TAKEOVER", "live_session_id": ctx.sid,
            "takeover_id": takeover_id, "scope": scope, "scope_id": scope_id, "instructor": actor, "started_at": ctx.at,
            "handoff_packet": packet, "version": 1})), ddb.NOT_EXISTS))
        plan.ops.append(typed.tx_put(M.TakeoverActiveItem.from_item(ddb.encode_item({
            "PK": spk(ctx.sid), "SK": f"TAKEOVER_ACTIVE#{scope}#{scope_id}", "type": "TAKEOVER_ACTIVE", "live_session_id": ctx.sid,
            "takeover_id": takeover_id, "scope": scope, "scope_id": scope_id, "started_at": ctx.at})), ddb.NOT_EXISTS,
            LiveError(409, "ALREADY_TAKEN_OVER", taken)))
        stale_ops, stale = self._stale_ai_recommendations(ctx, "takeover")
        plan.ops += stale_ops
        started = ctx.ev("instructor.takeover.started", {"takeover_id": takeover_id, "scope": scope, "scope_id": scope_id,
                                                         "instructor": actor, "stale_recommendations": stale})
        plan.events += [started, ctx.ev("instructor.handoff_packet", {"handoff_packet": packet, "takeover_id": takeover_id},
                                        "INSTRUCTOR", system=True, primary=started)]
        plan.result["handoff_packet"] = packet
        return plan

    def _release(self, ctx: Ctx, payload: dict) -> Plan:
        scope, scope_id = self._scope(payload)
        sentinel = ddb.get_item(CTX, spk(ctx.sid), f"TAKEOVER_ACTIVE#{scope}#{scope_id}")
        if sentinel is None:
            raise LiveError(409, "NO_ACTIVE_TAKEOVER", "no active takeover for that scope")
        tid = sentinel["takeover_id"]
        plan = Plan(bump=True)
        plan.ops += [ddb.Delete(CTX, sentinel["PK"], sentinel["SK"], ddb.EXISTS),
                     upd(spk(ctx.sid), f"TAKEOVER#{tid}", {"ended_at": ctx.at}, where=cond("attribute_not_exists(#ended_at)"))]
        if scope == "SESSION":
            plan.meta_set["control_mode"] = "AI_ACTIVE"
            plan.meta_remove.append("controller")
        else:
            parts = ([p] if (p := ctx.get(M.PartItem, f"PART#{scope_id}")) else []) if scope == "STUDENT" \
                else self._group_parts(ctx, scope_id)
            plan.ops += [upd(p.PK, p.SK, {"control_mode": "AI_ACTIVE"}) for p in parts]
        plan.events.append(ctx.ev("instructor.takeover.ended", {"takeover_id": tid, "scope": scope, "scope_id": scope_id,
                                                                "instructor": ctx.actor_id or "instructor"}))
        return plan

    def _participant_admin(self, ctx: Ctx, payload: dict) -> Plan:
        pid = str(payload.get("participant_id") or "")
        part = ctx.get(M.PartItem, f"PART#{pid}") if pid and "#" not in pid else None
        if part is None or part.removed_at is not None or part.role != "STUDENT":
            raise LiveError(404, "PARTICIPANT_NOT_FOUND", "no such student in this session")
        if ctx.command == "REMOVE_PARTICIPANT":
            return Plan([ctx.ev("participant.removed", {"participant_id": pid}, "INSTRUCTOR")],
                        ops=[upd(part.PK, part.SK, {"removed_at": ctx.at})])
        group = payload.get("group_id")
        if group is not None and (not isinstance(group, str) or not 0 < len(group) <= 40 or "#" in group):
            raise LiveError(422, "INVALID_GROUP", "group_id must be 1-40 characters without '#', or null to clear")
        op = upd(part.PK, part.SK, {"group_id": group} if group else {}, remove=[] if group else ["group_id"])
        return Plan([ctx.ev("participant.updated", {"participant_id": pid, "group_id": group}, "INSTRUCTOR")], ops=[op])

    # ------------------------------------------------------------------ handoff and recent events
    def _recent_events(self, sid: str, types: Sequence[str], who: str | None = None, limit: int = 12,
                       visible_to: str | None = None) -> list[dict]:
        """Newest-first events of the given types (at most 1,000 events are read). ``visible_to`` keeps what a participant sees."""
        out: list[dict] = []
        token = None
        for _ in range(5):
            if len(out) >= limit:
                break
            page = ddb.query_page(CTX, spk(sid), sk_begins="EVT#", forward=False, limit=200, next_token=token, consistent=True)
            for raw in page["items"]:
                if raw["event_type"] in types and (who is None or raw.get("actor_id") == who) and (
                        visible_to is None or raw["audience"] == "SESSION" or raw.get("audience_id") == visible_to):
                    evt = core.parse([raw])[0]
                    out.append({"event_type": evt.event_type, "actor_type": evt.actor_type, "actor_id": evt.actor_id,
                                "payload": evt.resolve("payload") or {}, "created_at": evt.created_at,
                                "audience": evt.audience, "audience_id": evt.audience_id})
                    if len(out) >= limit:
                        break
            token = page["next_token"]
            if not token:
                break
        return out

    _HANDOFF_EVENTS = ("student.question", "student.hint_requested", "student.confused", "tutor.message",
                      "activity.response.accepted")

    def _handoff(self, sid: str, s: dict, scope: str, scope_id: str) -> dict:
        recent = self._recent_events(sid, self._HANDOFF_EVENTS, None if scope == "SESSION" else scope_id)
        activity = (s.get("stage") or {}).get("activity")
        agg = self.get_activity_aggregate(sid, activity["activity_instance_id"]) if activity else None
        return lr.build_handoff_packet(s, scope, scope_id, recent, agg)

    def get_handoff_packet(self, sid: str, scope: str, scope_id: str) -> dict:
        meta, seq, _ = core.load_head(sid)
        return self._handoff(sid, core.session_view(meta, seq), scope, scope_id)

    def get_tutor_context(self, sid: str, participant_id: str | None = None) -> dict:
        snap = self.get_snapshot(sid, "STUDENT", participant_id)
        types = ("student.question", "tutor.message", "instructor.message", "scene.changed", "activity.opened", "activity.revealed")
        recent = self._recent_events(sid, types, limit=10, visible_to=participant_id or "")
        meta, seq, _ = core.load_head(sid)
        ctx = Ctx(sid, meta, seq, {}, "AI_TUTOR", None, "TUTOR_CONTEXT", "", None, core.now())
        return lr.build_tutor_context(snap, recent, self._ai_in_control(ctx, participant_id))
