"""Runtime widget specs (WSPEC) and widgets on the stage (WIDGET) on DynamoDB (design C3 §4.2 SHOW/UPDATE/HIDE_WIDGET, §4.6, §4.9).

``WIDGET`` items are the authoritative stage state (they replace ``session.stage.widgets``). A WSPEC is a runtime/scratch
spec; library specs (STATIC) stay in the authoring plane and are not stored here. Specs are read owner-scoped: staff see any,
a student only the specs of a session they joined.
"""
from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import uuid4

from mathbank_rest import stores, widgets
from mathbank_rest.live_runtime import LiveError
from mathbank_rest.models.ddb.content import ContentImage
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.live import core
from mathbank_rest.stores.live.commands import Ctx
from mathbank_rest.stores.live.core import CTX, Plan, cond, spk, upd

MAX_WIDGET_OPERATIONS = 500
LIFECYCLES = ("VALIDATED", "SHOWN", "PROMOTION_CANDIDATE", "PROMOTED_TO_TEMPLATE", "REJECTED")
REVIEWS = {"NOMINATE": ("PROMOTION_CANDIDATE", None, ("VALIDATED", "SHOWN")),
           "PROMOTE": ("PROMOTED_TO_TEMPLATE", "STATIC", ("PROMOTION_CANDIDATE",)),
           "REJECT": ("REJECTED", None, ("VALIDATED", "SHOWN", "PROMOTION_CANDIDATE"))}


def _iso(t: dt.datetime) -> str:
    return ddb.encode(t)


class WidgetsMixin:
    # ------------------------------------------------------------------ validation and storage
    def _ref_checker(self):
        content = stores.get_store("content")

        def check(kind: str, value: str) -> str | None:
            if kind == "problem_image_id":
                return None if typed.get(ContentImage, f"IMAGE#{value}", "META", consistent=False) else "unknown problem image"
            if kind == "problem_id":
                return None if content.get_problem_by_id(value) or content.get_problem_by_code(value) else "unknown problem"
            return None

        return check

    def get_widget_validation(self, spec: dict, audience: str = "STUDENT") -> dict:
        return widgets.validate(spec, self._ref_checker(), audience)

    def _wspec_ops(self, spec: dict, source_type: str, actor: str, sid: str | None, audience: str, at: dt.datetime,
                   lifecycle: str = "SHOWN") -> tuple[list[ddb.TxOp], dict]:
        result = widgets.validate(spec, self._ref_checker(), audience)
        if not result["valid"]:
            raise LiveError(422, "WIDGET_INVALID", "widget spec failed validation", {"errors": result["errors"]})
        normalized = result["normalized"]
        persistence = normalized["persistence"] if normalized["persistence"] in ("SESSION", "EPHEMERAL") else "SESSION"
        spec_id, created = str(uuid4()), _iso(at)
        ttl = ddb.epoch_after(1) if persistence == "EPHEMERAL" else (ddb.epoch_after(30) if sid is None else None)
        raw: dict[str, Any] = {
            "PK": f"WSPEC#{spec_id}", "SK": "META", "type": "WSPEC", "GSI2PK": f"WSPEC_LC#{lifecycle}", "GSI2SK": f"{created}#{spec_id}",
            "widget_spec_id": spec_id, "widget_type": normalized["widget_type"], "spec_version": normalized["version"],
            "title": normalized["title"], "spec": normalized, "lifecycle": lifecycle, "persistence": persistence,
            "live_session_id": sid, "source_type": source_type, "source_lineage": normalized.get("source_lineage") or {},
            "validation": {"errors": [], "warnings": result["warnings"]}, "content_hash": widgets.content_hash(normalized),
            "created_by": actor, "created_at": created, "ttl": ttl, "version": 1}
        if sid:
            raw["GSI1PK"], raw["GSI1SK"] = f"SESSION#{sid}", f"WSPEC#{created}"
        item = M.WspecItem.from_item(ddb.encode_item(raw))
        return [typed.tx_put(item, ddb.NOT_EXISTS)], {"widget_spec_id": spec_id, "spec": normalized, "warnings": result["warnings"]}

    def store_widget_spec(self, spec: dict, source_type: str, actor: str, sid: str | None = None,
                          audience: str = "STUDENT") -> dict:
        if sid and ddb.get_item(CTX, spk(sid), "META") is None:
            raise LiveError(404, "SESSION_NOT_FOUND", "live session not found")
        ops, stored = self._wspec_ops(spec, source_type, actor, sid, audience, core.now(), "VALIDATED")
        ddb.transact(ops)
        return core.jsonable(stored)

    # ------------------------------------------------------------------ the stage
    def _widget_put_ops(self, ctx: Ctx, instance_id: str, spec_id: str, spec: dict, source: str) -> list[ddb.TxOp]:
        existing = ctx.get(M.WidgetItem, f"WIDGET#{instance_id}") if "#" not in instance_id else None
        if "#" in instance_id:
            raise LiveError(422, "INVALID_ID", core.ID_PATTERN_ERROR)
        state_version = existing.state_version + 1 if existing else 1
        item = M.WidgetItem.from_item(ddb.encode_item({
            "PK": spk(ctx.sid), "SK": f"WIDGET#{instance_id}", "type": "WIDGET", "live_session_id": ctx.sid,
            "widget_instance_id": instance_id, "widget_spec_id": spec_id, "spec": spec, "spec_source": source, "state": {},
            "visible": True, "state_version": state_version, "updated_at": ctx.at, "version": state_version}))
        where = cond("#state_version = :sv", sv=existing.state_version) if existing else ddb.NOT_EXISTS
        return [typed.tx_put(item, where)]

    def _show_widget(self, ctx: Ctx, payload: dict) -> Plan:
        instance_id = payload.get("widget_instance_id") or f"w-{uuid4().hex[:10]}"
        ops: list[ddb.TxOp] = []
        if payload.get("widget_spec_id"):
            spec_id = str(payload["widget_spec_id"])
            row = typed.get(M.WspecItem, f"WSPEC#{spec_id}", "META", consistent=True) if "#" not in spec_id else None
            if row is None or row.lifecycle == "REJECTED":
                raise LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found or not showable")
            spec = row.resolve("spec")
            if row.lifecycle == "VALIDATED":
                ops.append(upd(row.PK, row.SK, {"lifecycle": "SHOWN", "GSI2PK": "WSPEC_LC#SHOWN"},
                               where=cond("#lifecycle = :v", v="VALIDATED")))
        else:
            source = {"AI_TUTOR": "LIVE_AGENT_CREATED"}.get(ctx.actor_type, "INSTRUCTOR_CREATED")
            wops, stored = self._wspec_ops(payload.get("spec") or {}, payload.get("source_type") or source,
                                           ctx.actor_id or ctx.actor_type, ctx.sid, "STUDENT", ctx.at)
            ops += wops
            spec_id, spec = stored["widget_spec_id"], stored["spec"]
        ops += self._widget_put_ops(ctx, instance_id, spec_id, spec, "WSPEC")
        return Plan([ctx.ev("widget.shown", {"widget_instance_id": instance_id, "widget_spec_id": spec_id, "spec": spec})],
                    ops=ops, bump=True)

    @staticmethod
    def _visible_widget(ctx: Ctx, instance_id: Any) -> M.WidgetItem:
        w = ctx.get(M.WidgetItem, f"WIDGET#{instance_id}") if instance_id and "#" not in str(instance_id) else None
        if w is None or not w.visible:
            raise LiveError(404, "WIDGET_INSTANCE_NOT_FOUND", "widget instance is not on stage")
        return w

    def _update_widget(self, ctx: Ctx, payload: dict) -> Plan:
        instance_id = payload.get("widget_instance_id")
        w = self._visible_widget(ctx, instance_id)
        spec, operations = w.resolve("spec"), payload.get("operations") or []
        errors = widgets.validate_operations(spec, operations)
        if errors:
            raise LiveError(422, "WIDGET_OPERATIONS_INVALID", "widget operations failed validation", {"errors": errors})
        state = dict(w.resolve("state") or {})
        state.setdefault("operations", []).extend(operations)
        state.update(payload.get("state") or {})
        if len(state["operations"]) > MAX_WIDGET_OPERATIONS:
            raise LiveError(413, "WIDGET_STATE_TOO_LARGE", f"a widget keeps at most {MAX_WIDGET_OPERATIONS} operations")
        raw = w.to_item()
        raw.pop("state_ref", None)
        raw.pop("spec_ref", None)
        raw.update({"spec": spec, "state": core.jsonable(state), "state_version": w.state_version + 1, "version": w.state_version + 1,
                    "updated_at": _iso(ctx.at)})
        put = typed.tx_put(M.WidgetItem.from_item(raw), cond("#state_version = :sv AND #visible = :t", sv=w.state_version, t=True))
        return Plan([ctx.ev("widget.updated", {"widget_instance_id": instance_id, "operations": operations, "state": state})],
                    ops=[put], bump=True)

    def _hide_widget(self, ctx: Ctx, payload: dict) -> Plan:
        instance_id = payload.get("widget_instance_id")
        w = self._visible_widget(ctx, instance_id)
        op = upd(w.PK, w.SK, {"visible": False}, where=cond("#visible = :t AND #state_version = :sv", t=True, sv=w.state_version))
        return Plan([ctx.ev("widget.hidden", {"widget_instance_id": instance_id})], ops=[op], bump=True)

    # ------------------------------------------------------------------ specs: reads and review
    @staticmethod
    def _spec_view(item: M.WspecItem) -> dict:
        return {"widget_spec_id": str(item.widget_spec_id), "widget_type": item.widget_type, "spec_version": item.spec_version,
                "title": item.title, "spec": item.resolve("spec"), "lifecycle": item.lifecycle, "persistence": item.persistence,
                "live_session_id": str(item.live_session_id) if item.live_session_id else None, "source_type": item.source_type,
                "source_lineage": item.resolve("source_lineage"), "validation": item.resolve("validation"),
                "content_hash": item.content_hash, "created_by": item.created_by, "created_at": item.created_at,
                "expires_at": dt.datetime.fromtimestamp(item.ttl, dt.UTC) if item.ttl else item.expires_at,
                "reviewed_by": item.reviewed_by, "reviewed_at": item.reviewed_at}

    def list_widget_specs(self, lifecycle: str | None = None, persistence: str | None = None, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        rows: list[dict] = []
        for lc in [lifecycle] if lifecycle else LIFECYCLES:
            rows += ddb.query_page(CTX, f"WSPEC_LC#{lc}", index="GSI2", forward=False, limit=limit)["items"]
        rows = [r for r in rows if not persistence or r.get("persistence") == persistence]
        rows.sort(key=lambda r: r["GSI2SK"], reverse=True)
        full = {r["PK"]: r for r in ddb.batch_get(CTX, [(r["PK"], "META") for r in rows[:limit]], consistent=True)}
        return core.jsonable([self._spec_view(M.WspecItem.from_item(full[r["PK"]])) for r in rows[:limit] if r["PK"] in full])

    def get_widget_spec(self, spec_id: str, role: str, student_id: str | None = None) -> dict:
        row = ddb.get_item(CTX, f"WSPEC#{spec_id}", "META") if "#" not in spec_id else None
        if row is None:
            raise LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found")
        item = M.WspecItem.from_item(row)
        view = self._spec_view(item)
        if role == "ADMIN":
            return core.jsonable(view)
        if item.lifecycle == "REJECTED":
            raise LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found")
        if item.persistence != "STATIC":
            part = ddb.get_item(CTX, spk(str(item.live_session_id)), f"PART#student:{student_id}") if item.live_session_id else None
            if part is None or part.get("removed_at"):
                raise LiveError(403, "WIDGET_FORBIDDEN", "widget spec belongs to another session")
        return core.jsonable({k: v for k, v in view.items() if k not in ("created_by", "reviewed_by", "reviewed_at")})

    def review_widget_spec(self, spec_id: str, decision: str, actor_id: str) -> dict:
        """NOMINATE / REJECT / PROMOTE, with the reviewer taken from the credential. PROMOTE here is the runtime-side transition
        only: publishing the library copy to the authoring plane and ``mb-content`` is an authoring-plane write (WP10)."""
        item = typed.get(M.WspecItem, f"WSPEC#{spec_id}", "META", consistent=True) if "#" not in spec_id else None
        if item is None:
            raise LiveError(404, "WIDGET_NOT_FOUND", "widget spec not found")
        lifecycle, persistence, allowed = REVIEWS[decision]
        if item.lifecycle == lifecycle:
            raise LiveError(409, "ALREADY_REVIEWED", f"widget spec is already {lifecycle}")
        if decision == "PROMOTE" and item.lifecycle != "PROMOTION_CANDIDATE":
            raise LiveError(409, "NOT_A_CANDIDATE", "nominate the widget before promoting it")
        if item.lifecycle not in allowed:
            raise LiveError(409, "INVALID_TRANSITION", f"a {item.lifecycle} widget spec cannot be {decision.lower()}d")
        sets: dict[str, Any] = {"lifecycle": lifecycle, "GSI2PK": f"WSPEC_LC#{lifecycle}", "reviewed_by": actor_id,
                                "reviewed_at": core.now()}
        if persistence:
            sets["persistence"] = persistence
        op = upd(item.PK, item.SK, sets, remove=["ttl"] if decision != "REJECT" else [],
                 where=cond("#lifecycle = :cur", cur=item.lifecycle), conflict=LiveError(409, "REVIEW_NOT_APPLIED", "widget spec changed; retry"))
        ddb.transact([op])
        return {"widget_spec_id": spec_id, "lifecycle": lifecycle, "persistence": persistence or "unchanged"}
