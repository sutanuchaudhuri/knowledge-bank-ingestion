"""Sessions on DynamoDB: create, list, join, snapshots, the event cursor (design C3 §2 patterns 1-8, 15-16, 27-28)."""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Any
from uuid import uuid4

from mathbank_rest import live_runtime as lr
from mathbank_rest import stores
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.ddb.live import LiveEvt
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import UniqueViolation
from mathbank_rest.stores.live import core
from mathbank_rest.stores.live.core import CTX, jsonable, spk

MAX_TOPICS = 90          # 7 fixed items + one TOPICRUN per topic must fit one 100-item transaction (plan: +1 for session_count)
JOIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _month(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).strftime("%Y-%m")


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


class SessionsMixin:
    # ------------------------------------------------------------------ create / list / join
    def create_session(self, body: dict, actor: str = "admin") -> dict:
        core.check_ids(actor)
        body = dict(body)
        topics = [dict(t) for t in body.get("topics") or []]
        plan_id = body.get("plan_id")
        limits = {"course_limit_seconds": int(body.get("course_limit_seconds") or 0),
                  "interaction_buffer_seconds": int(body.get("interaction_buffer_seconds") or 0),
                  "hard_limit": bool(body.get("hard_limit", False))}
        plan_version = None
        if plan_id:
            plan = typed.get(M.PlanItem, f"PLAN#{plan_id}", "META", consistent=True)
            if plan is None:
                raise LiveError(404, "PLAN_NOT_FOUND", "presentation plan not found")
            if plan.status not in ("APPROVED", "PUBLISHED"):
                raise LiveError(409, "PLAN_NOT_APPROVED", "only approved or published plans can run live")
            topics = [dict(t) for t in plan.resolve("topics") or []]
            limits = {"course_limit_seconds": plan.course_limit_seconds,
                      "interaction_buffer_seconds": plan.interaction_buffer_seconds, "hard_limit": plan.hard_limit}
            body["title"] = body.get("title") or plan.title
            plan_version = plan.version
        if not topics:
            topics = [{"ordinal": 0, "topic_key": "main", "title": body.get("title") or "Live session",
                       "planned_seconds": limits["course_limit_seconds"] or 1800, "required": True, "scenes": []}]
        if len(topics) > MAX_TOPICS:
            raise LiveError(422, "TOO_MANY_TOPICS", f"a live session supports at most {MAX_TOPICS} topics")
        for i, t in enumerate(topics):
            t.setdefault("ordinal", i)
            t.setdefault("scenes", [])
            t.setdefault("required", True)
            t["planned_seconds"] = int(t.get("planned_seconds") or 300)
        if limits["course_limit_seconds"] <= 0:
            limits["course_limit_seconds"] = sum(t["planned_seconds"] for t in topics)
        for _ in range(20):
            code = "".join(secrets.choice(JOIN_ALPHABET) for _ in range(6))
            try:
                return self._create_session(body, actor, topics, limits, plan_id, plan_version, code)
            except UniqueViolation as exc:
                if exc.field != "join_code":
                    raise
        raise LiveError(503, "JOIN_CODE_EXHAUSTED", "could not allocate a join code")

    def _create_session(self, body: dict, actor: str, topics: list[dict], limits: dict, plan_id: str | None,
                        plan_version: int | None, code: str) -> dict:
        sid, created = str(uuid4()), core.now()
        title = body.get("title") or "Live session"
        pid = actor if actor.startswith("instructor:") else f"instructor:{actor}"
        name = pid.removeprefix("instructor:")
        pk = spk(sid)
        meta_raw: dict[str, Any] = {
            "PK": pk, "SK": "META", "type": "SESSION", "live_session_id": sid, "title": title, "join_code": code,
            "status": "SCHEDULED", "control_mode": body.get("control_mode") or "AI_ACTIVE", "agent_locked": False,
            "state_version": 1, "current_topic_index": 0, "current_scene_index": 0, "extension_seconds": 0,
            "paused_total_seconds": 0, "topics": jsonable(topics), "owner_actor_id": actor, "created_by": actor,
            "created_at": created, "updated_at": created, "version": 1,
            "GSI2PK": f"LIVESESSIONS#{_month(created)}", "GSI2SK": f"{_iso(created)}#{sid}", **limits}
        if plan_id:
            meta_raw.update({"plan_id": plan_id, "plan_version": plan_version, "GSI1PK": f"PLAN#{plan_id}",
                             "GSI1SK": f"LIVE#{_iso(created)}#{sid}"})
        meta = M.SessionItem.from_item(ddb.encode_item(meta_raw))
        ev = core.Ev("session.created", {"title": body.get("title"), "topics": len(topics)}, "INSTRUCTOR", actor)
        env = core.envelope(sid, ev, 1, 1, created)
        ops = [
            typed.tx_put(meta, ddb.NOT_EXISTS, label="session"),
            typed.tx_put(M.SeqItem.from_item({"PK": pk, "SK": "SEQ", "type": "SEQ", "live_session_id": sid, "last_sequence": 1,
                                              "version": 1}), ddb.NOT_EXISTS),
            typed.tx_put(M.JoincodeItem.from_item({"PK": f"JOINCODE#{code}", "SK": "JOINCODE", "type": "JOINCODE",
                                                   "live_session_id": sid, "created_at": _iso(created), "version": 1}),
                         ddb.NOT_EXISTS, UniqueViolation("join_code", code)),
            typed.tx_put(M.StaffItem.from_item({
                "PK": pk, "SK": f"STAFF#{actor}", "type": "STAFF", "live_session_id": sid, "actor_id": actor, "role": "OWNER",
                "title": title, "status": "SCHEDULED", "created_at": _iso(created), "version": 1,
                "GSI1PK": f"STAFF#{actor}", "GSI1SK": f"LIVE#{_iso(created)}#{sid}"}), ddb.NOT_EXISTS),
            typed.tx_put(M.PartItem.from_item({
                "PK": pk, "SK": f"PART#{pid}", "type": "PART", "live_session_id": sid, "participant_id": pid,
                "role": "INSTRUCTOR", "display_name": name, "control_mode": "AI_ACTIVE", "confused": False,
                "joined_at": _iso(created), "last_seen_at": _iso(created), "version": 1}), ddb.NOT_EXISTS),
        ]
        for t in topics:
            ops.append(typed.tx_put(M.TopicrunItem.from_item({
                "PK": pk, "SK": f"TOPICRUN#{int(t['ordinal']):04d}", "type": "TOPICRUN", "live_session_id": sid,
                "topic_index": int(t["ordinal"]), "title": t["title"], "planned_seconds": t["planned_seconds"],
                "status": "PENDING", "version": 1}), ddb.NOT_EXISTS))
        ops.append(typed.tx_put(LiveEvt(PK=pk, SK=core.evt_sk(1), type="EVT", live_session_id=sid, sequence=1, event_id=ev.event_id,
                                        event_type=ev.event_type, session_version=1, actor_type="INSTRUCTOR", actor_id=actor,
                                        audience="SESSION", payload=env["payload"], created_at=created), ddb.NOT_EXISTS))
        if plan_id:
            ops.append(core.upd(f"PLAN#{plan_id}", "META", {}, adds={"session_count": 1}, version=False,
                                where=core.cond("#status IN (:a, :p)", a="APPROVED", p="PUBLISHED"),
                                conflict=LiveError(409, "PLAN_NOT_APPROVED", "only approved or published plans can run live")))
        ddb.transact(ops)
        return jsonable(core.session_view(meta, M.SeqItem.from_item({"PK": pk, "SK": "SEQ", "type": "SEQ", "live_session_id": sid,
                                                                     "last_sequence": 1})))

    def list_sessions(self, limit: int = 50, *, actor_id: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        if actor_id and not core.is_service(actor_id):
            page = ddb.query_page(CTX, f"STAFF#{actor_id}", index="GSI1", sk_begins="LIVE#", forward=False, limit=limit)
            sids = [r["live_session_id"] for r in page["items"]]
            metas = ddb.batch_get(CTX, [(spk(s), "META") for s in sids], consistent=True)
            by_id = {r["live_session_id"]: r for r in metas}
            return [self._summary(M.SessionItem.from_item(by_id[s])) for s in sids if s in by_id]
        return self.list_admin_sessions(limit=limit)

    def list_admin_sessions(self, *, status: str | None = None, q: str | None = None, limit: int = 50) -> list[dict]:
        """Every session, newest first: GSI2 month partitions walked backwards (a listing, never a scan)."""
        limit = max(1, min(int(limit), 200))
        month = core.now().replace(day=1)
        found: list[str] = []
        for _ in range(36):
            token = None
            while len(found) < limit * 4:
                page = ddb.query_page(CTX, f"LIVESESSIONS#{_month(month)}", index="GSI2", forward=False, limit=200, next_token=token)
                for r in page["items"]:
                    if (status and r.get("status") != status) or (q and q.lower() not in (r.get("title") or "").lower()):
                        continue
                    found.append(r["PK"].split("#", 1)[1])
                token = page["next_token"]
                if not token:
                    break
            if len(found) >= limit:
                break
            month = (month - dt.timedelta(days=1)).replace(day=1)
        found = found[:limit]
        metas = {r["live_session_id"]: r for r in ddb.batch_get(CTX, [(spk(s), "META") for s in found], consistent=True)}
        return [self._summary(M.SessionItem.from_item(metas[s])) for s in found if s in metas]

    @staticmethod
    def _summary(meta: M.SessionItem) -> dict:
        view = core.session_view(meta)
        view["owner_actor_id"] = meta.owner_actor_id
        return jsonable(view)

    def join_session(self, join_code: str, student_id: str, display_name: str | None = None) -> dict:
        code = (join_code or "").strip().upper()
        pointer = ddb.get_item(CTX, f"JOINCODE#{code}", "JOINCODE") if code and "#" not in code else None
        if pointer is None:
            raise LiveError(404, "JOIN_CODE_NOT_FOUND", "no live session with that join code")
        sid, pid = pointer["live_session_id"], f"student:{student_id}"
        name = display_name
        for attempt in range(core.MAX_ATTEMPTS):
            meta, seq, rows = core.load_head(sid, [(spk(sid), f"PART#{pid}")])
            if meta.status in ("COMPLETED", "CANCELLED"):
                raise LiveError(409, "SESSION_ENDED", "that live session has ended")
            existing = rows.get((spk(sid), f"PART#{pid}"))
            if existing is not None:
                part = M.PartItem.from_item(existing)
                if part.removed_at is not None:
                    raise LiveError(403, "PARTICIPANT_REMOVED", "you were removed from this live session")
                ddb.transact([core.upd(spk(sid), f"PART#{pid}", {"last_seen_at": core.now()})])
                return {"session_id": sid, "participant_id": pid, "display_name": part.display_name}
            name = name or self._learner_display_name(student_id)
            at = core.now()
            part = M.PartItem.from_item({
                "PK": spk(sid), "SK": f"PART#{pid}", "type": "PART", "live_session_id": sid, "participant_id": pid, "role": "STUDENT",
                "student_id": student_id, "display_name": name, "control_mode": "AI_ACTIVE", "confused": False,
                "joined_at": _iso(at), "last_seen_at": _iso(at), "version": 1, "GSI1PK": f"STUDENT#{student_id}",
                "GSI1SK": f"LIVE#{_iso(at)}#{sid}"})
            plan = core.Plan(events=[core.Ev("participant.joined", {"participant_id": pid, "display_name": name}, "STUDENT", pid)],
                             ops=[typed.tx_put(part, ddb.NOT_EXISTS, core.Retry())], require_open=False)
            plan.ops.append(ddb.Check(CTX, spk(sid), "META", ddb.Cond("NOT (#status IN (:c, :x))", {"#status": "status"},
                                                                    {":c": "COMPLETED", ":x": "CANCELLED"}),
                                      LiveError(409, "SESSION_ENDED", "that live session has ended")))
            try:
                core.commit(meta, seq, plan, at=at)
                return {"session_id": sid, "participant_id": pid, "display_name": name}
            except core.RETRYABLE:
                core.sleep_jitter(attempt)
        raise LiveError(503, "LIVE_CONTENTION", "the session is busy; retry")

    @staticmethod
    def _learner_display_name(student_id: str) -> str:
        from uuid import UUID

        try:
            profile = stores.get_store("learner").get_student_profile(UUID(student_id))
        except (ValueError, TypeError):
            profile = None
        return (profile or {}).get("display_name") or "Student"

    # ------------------------------------------------------------------ reads
    def get_participant(self, sid: str, participant_id: str) -> dict | None:
        row = ddb.get_item(CTX, spk(sid), f"PART#{participant_id}") if "#" not in participant_id else None
        if row is None:
            return None
        part = M.PartItem.from_item(row)
        return None if part.removed_at is not None else core.participant_dict(part)

    def get_staff_access(self, sid: str, actor_id: str) -> None:
        if core.is_service(actor_id):
            if ddb.get_item(CTX, spk(sid), "META") is None:
                raise LiveError(404, "SESSION_NOT_FOUND", "live session not found")
            return
        if "#" in actor_id or ddb.get_item(CTX, spk(sid), f"STAFF#{actor_id}") is None:
            raise LiveError(403, "NOT_SESSION_STAFF", "you do not staff this live session")

    def get_realtime_head(self, sid: str) -> dict:
        meta, seq, _ = core.load_head(sid)
        return {"state_version": meta.state_version, "last_sequence": seq.last_sequence}

    def get_time_state(self, sid: str) -> dict:
        meta, _, _ = core.load_head(sid)
        return jsonable(lr.time_state(core.session_view(meta)))

    def list_events(self, sid: str, after_sequence: int = 0, limit: int = 500, role: str = "INSTRUCTOR",
                    participant_id: str | None = None, group_id: str | None = None) -> dict:
        """The gateway cursor: one strongly consistent key-range query from ``after_sequence + 1``. A student's page is
        filled with *visible* events (the read continues past events they may not see), and ``next_after`` is the last
        sequence read, so the cursor always advances."""
        meta, seq, _ = core.load_head(sid)
        limit = max(1, min(int(limit), 1000))
        events: list[dict] = []
        cursor = max(0, int(after_sequence))
        token, done = None, False
        while len(events) < limit and not done:
            page = ddb.query_page(CTX, spk(sid), sk_between=(core.evt_sk(cursor + 1), core.evt_sk(999_999_999_999)),
                                  limit=min(limit - len(events), 200) if role in lr.STAFF else 200, next_token=token, consistent=True)
            for raw in page["items"]:
                evt = LiveEvt.from_item(raw)
                cursor = evt.sequence
                e = {"event_id": str(evt.event_id), "event_type": evt.event_type, "session_id": sid, "sequence": evt.sequence,
                     "session_version": evt.session_version, "correlation_id": evt.correlation_id, "causation_id": evt.causation_id,
                     "actor_type": evt.actor_type, "actor_id": evt.actor_id, "audience": evt.audience,
                     "audience_id": evt.audience_id, "payload": evt.resolve("payload") or {}, "timestamp": evt.created_at}
                if role in lr.STAFF or lr._visible(e, participant_id, group_id):
                    events.append(jsonable(e))
                if len(events) >= limit:
                    done = True
                    break
            token = page["next_token"]
            if not token:
                done = True
        return {"events": events, "last_sequence": seq.last_sequence, "next_after": cursor}

    def get_snapshot(self, sid: str, role: str = "INSTRUCTOR", participant_id: str | None = None) -> dict:
        meta, seq, _ = core.load_head(sid)
        items = core.parse(core.partition(spk(sid), "WIDGET#"))
        stage_widgets = {w.widget_instance_id: {"widget_spec_id": str(w.widget_spec_id), "spec": w.resolve("spec"),
                                                "state": w.resolve("state") or {}, "visible": True}
                         for w in items if w.visible}
        s = core.session_view(meta, seq, stage_widgets)
        topics = s["topics"]
        idx = meta.current_topic_index
        activity = s["stage"]["activity"]
        me = self.get_participant(sid, participant_id) if participant_id else None
        view: dict[str, Any] = {
            "session_id": sid, "title": meta.title, "status": meta.status, "join_code": meta.join_code,
            "control_mode": meta.control_mode, "agent_locked": meta.agent_locked, "state_version": meta.state_version,
            "last_sequence": seq.last_sequence, "current_topic_index": idx, "current_scene_index": meta.current_scene_index,
            "topic": topics[idx] if idx < len(topics) else None,
            "topics": [{"ordinal": t["ordinal"], "title": t["title"], "planned_seconds": t["planned_seconds"],
                        "required": t.get("required", True)} for t in topics],
            "widgets": [{"widget_instance_id": k, **v} for k, v in stage_widgets.items()],
            "activity": activity, "time": lr.time_state(s), "me": me}
        if role in lr.STAFF:
            parts = [p for p in core.parse(core.partition(spk(sid), "PART#")) if p.removed_at is None]
            view["participants"] = [{"participant_id": p.participant_id, "role": p.role, "display_name": p.display_name,
                                     "group_id": p.group_id, "control_mode": p.control_mode, "confused": p.confused,
                                     "last_seen_at": p.last_seen_at} for p in sorted(parts, key=lambda p: p.joined_at)]
            view["recommendations"] = self.list_recommendations(sid, "PROPOSED")
            if activity:
                view["activity_aggregate"] = self.get_activity_aggregate(sid, activity["activity_instance_id"])
            view["takeovers"] = [t for t in self.list_takeovers(sid) if t["ended_at"] is None]
            view["topic_runs"] = [{"topic_index": r.topic_index, "title": r.title, "planned_seconds": r.planned_seconds,
                                   "actual_seconds": r.actual_seconds, "status": r.status}
                                  for r in sorted(core.parse(core.partition(spk(sid), "TOPICRUN#")), key=lambda r: r.topic_index)]
        elif activity and activity.get("status") == "REVEALED":
            view["activity_aggregate"] = self.get_activity_aggregate(sid, activity["activity_instance_id"])
        return jsonable(view)

    def list_takeovers(self, sid: str) -> list[dict]:
        items = core.parse(core.partition(spk(sid), "TAKEOVER#"))
        items = [t for t in items if t.type == "TAKEOVER"]
        return [jsonable({"takeover_id": str(t.takeover_id), "scope": t.scope, "scope_id": t.scope_id, "instructor": t.instructor,
                          "started_at": t.started_at, "ended_at": t.ended_at})
                for t in sorted(items, key=lambda t: t.started_at, reverse=True)]

    def list_commands(self, sid: str, status: str | None = None, include_packet: bool = False, limit: int = 100) -> list[dict]:
        """Receipts of a session (the rejected-command audit). ``handoff_packet`` is omitted unless ``include_packet``."""
        out = []
        for c in core.parse(core.partition(spk(sid), "CMD#")):
            if status and c.status != status:
                continue
            result = dict(c.resolve("result") or {})
            if not include_packet:
                result.pop("handoff_packet", None)
            out.append({"actor_id": c.actor_id, "actor_type": c.actor_type, "client_command_id": c.client_command_id,
                        "command_type": c.command_type, "status": c.status, "created_at": c.created_at, "result": result})
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return jsonable(out[:max(1, min(int(limit), 200))])

    def list_learner_live_sessions(self, student_id: str, limit: int = 50) -> list[dict]:
        page = ddb.query_page(CTX, f"STUDENT#{student_id}", index="GSI1", sk_begins="LIVE#", forward=False,
                              limit=max(1, min(int(limit), 200)))
        sids = [r["PK"].split("#", 1)[1] for r in page["items"]]
        metas = {r["live_session_id"]: r for r in ddb.batch_get(CTX, [(spk(s), "META") for s in sids])}
        return [jsonable({"session_id": s, "title": m["title"], "status": m["status"], "joined_at": r.get("joined_at")})
                for s, r in zip(sids, page["items"], strict=True) if (m := metas.get(s)) is not None]

    def list_learner_live_activities(self, student_id: str, limit: int = 50) -> list[dict]:
        """The student's own live answers (key condition = the caller's id). Correctness is shown only for revealed runs."""
        page = ddb.query_page(CTX, f"STUDENT#{student_id}", index="GSI1", sk_begins="LIVERESP#", forward=False,
                              limit=max(1, min(int(limit), 200)))
        keys = [(r["PK"], r["SK"]) for r in page["items"]]
        rows = [M.RespItem.from_item(r) for r in ddb.batch_get(CTX, keys)]
        acts = {(r.PK, f"ACT#{r.activity_instance_id}"): None for r in rows}
        for raw in ddb.batch_get(CTX, list(acts)):
            acts[(raw["PK"], raw["SK"])] = M.ActItem.from_item(raw)
        out = []
        for r in sorted(rows, key=lambda r: r.submitted_at, reverse=True):
            act = acts.get((r.PK, f"ACT#{r.activity_instance_id}"))
            revealed = act is not None and act.status == "REVEALED"
            out.append({"session_id": str(r.live_session_id), "activity_instance_id": str(r.activity_instance_id),
                        "prompt": (act.resolve("public") or {}).get("prompt") if act else None,
                        "response": r.resolve("response"), "submitted_at": r.submitted_at, "attempt_no": r.attempt_no,
                        "status": act.status if act else None, "is_correct": r.is_correct if revealed else None})
        return jsonable(out)
