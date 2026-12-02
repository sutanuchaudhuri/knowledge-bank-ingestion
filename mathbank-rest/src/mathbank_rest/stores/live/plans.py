"""Presentation plans and the admin chat on DynamoDB (design C3 §4.8).

Pure plan logic (``validate_plan``, ``apply_operations``, ``parse_admin_message``, ``patch_impact`` ...) stays in
``authoring``; this module is the persistence. A plan's optimistic-concurrency counter is ``revision`` (``version`` is the
plan's own version number), every edit is a conditional update on ``revision`` and an editable status, and the "one
published / one editable version per key" and ``UNIQUE(plan_key, version)`` rules are sentinel items written in the same
transaction (AUT-S01, AUT-S02). Patches remember the revision they were proposed against (AUT-S06).
"""
from __future__ import annotations

import datetime as dt
import re
import secrets
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from mathbank_rest import authoring
from mathbank_rest.authoring import AuthoringError
from mathbank_rest.models.manual import live_runtime as M
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import ConditionFailed
from mathbank_rest.stores.live import core
from mathbank_rest.stores.live.core import CTX, cond, upd

EDITABLE = ("DRAFT", "APPROVED")
IMMUTABLE = ("PUBLISHED", "SUPERSEDED")
MAX_PLAN_TOPICS_BYTES = 200_000


def _iso(t: dt.datetime) -> str:
    return ddb.encode(t)


def _not_found(what: str) -> AuthoringError:
    return AuthoringError(404, "NOT_FOUND", f"{what} not found")


def _ids(*values: str) -> None:
    for v in values:
        if "#" in v or not v:
            raise AuthoringError(422, "INVALID_ID", core.ID_PATTERN_ERROR)


class PlansMixin:
    # ------------------------------------------------------------------ shapes
    @staticmethod
    def _plan_dict(p: M.PlanItem) -> dict:
        topics = [{"topic_id": t.get("topic_id"), "ordinal": t["ordinal"], "title": t["title"], "concept": t.get("concept"),
                   "problem_ref": t.get("problem_ref"), "planned_seconds": t["planned_seconds"], "min_seconds": t.get("min_seconds"),
                   "max_seconds": t.get("max_seconds"), "required": t.get("required", True), "scenes": t.get("scenes") or []}
                  for t in sorted(p.resolve("topics") or [], key=lambda t: int(t["ordinal"]))]
        plan = {"plan_id": str(p.plan_id), "plan_key": p.plan_key, "version": p.version,
                "parent_plan_id": str(p.parent_plan_id) if p.parent_plan_id else None, "title": p.title, "description": p.description,
                "status": p.status, "course_limit_seconds": p.course_limit_seconds,
                "interaction_buffer_seconds": p.interaction_buffer_seconds, "hard_limit": p.hard_limit, "created_by": p.created_by,
                "created_at": p.created_at, "updated_at": p.updated_at, "approved_at": p.approved_at, "approved_by": p.approved_by,
                "published_at": p.published_at, "published_by": p.published_by, "revision": p.revision,
                "session_count": p.session_count, "topics": topics}
        plan["timing"] = authoring.timing_summary(plan)
        return plan

    @staticmethod
    def _topics_for_save(topics: list[dict]) -> list[dict]:
        out = []
        for i, t in enumerate(sorted(topics, key=lambda t: int(t.get("ordinal", 0)))):
            out.append({"topic_id": str(t.get("topic_id") or uuid4()), "ordinal": i, "title": t["title"], "concept": t.get("concept"),
                        "problem_ref": t.get("problem_ref"), "planned_seconds": int(t["planned_seconds"]),
                        "min_seconds": t.get("min_seconds"), "max_seconds": t.get("max_seconds"),
                        "required": bool(t.get("required", True)),
                        "scenes": [{**s, "scene_id": s.get("scene_id") or f"sc_{secrets.token_hex(4)}"} for s in (t.get("scenes") or [])]})
        if len(str(out)) > MAX_PLAN_TOPICS_BYTES:
            raise AuthoringError(422, "PLAN_TOO_LARGE", "the plan's topics are too large")
        return out

    def _plan_item(self, plan_id: str) -> M.PlanItem:
        item = typed.get(M.PlanItem, f"PLAN#{plan_id}", "META", consistent=True) if plan_id and "#" not in plan_id else None
        if item is None:
            raise _not_found("presentation plan")
        return item

    def get_plan(self, plan_id: str) -> dict:
        return core.jsonable(self._plan_dict(self._plan_item(plan_id)))

    # ------------------------------------------------------------------ writes
    def _update_op(self, cur: M.PlanItem, changes: dict[str, Any], *, remove: list[str] | None = None, status_in=EDITABLE) -> ddb.TxOp:
        """Conditional update of one plan on (revision, status); stamps ``updated_at`` + GSI2SK and bumps ``revision``."""
        at = core.now()
        values = typed.validate_changes(M.PlanItem, {**changes, "revision": cur.revision + 1})
        values["GSI2SK"] = f"{_iso(at)}#{cur.plan_id}"
        rm = [*(remove or []), *(a + "_ref" for a in changes if a in M.PlanItem.OFFLOADED)]
        marks = ", ".join(f":st{i}" for i in range(len(status_in)))
        where = core.and_(core.cond("#revision = :rv", rv=cur.revision), ddb.Cond(
            f"#status IN ({marks})", {"#status": "status"}, {f":st{i}": s for i, s in enumerate(status_in)}))
        return upd(cur.PK, cur.SK, values, remove=rm, where=where, version=False)

    def _edit_plan(self, plan_id: str, mutate: Callable[[dict], dict], expected_revision: int | None = None) -> dict:
        cur = self._plan_item(plan_id)
        if cur.status in IMMUTABLE:
            raise AuthoringError(409, "PLAN_IMMUTABLE", "published plans are immutable; create a new version first")
        if expected_revision is not None and int(expected_revision) != cur.revision:
            raise AuthoringError(409, "REVISION_CONFLICT", "the plan changed since you read it", {"current_revision": cur.revision})
        plan = mutate(self._plan_dict(cur))
        changes = {"title": plan["title"], "description": plan.get("description"), "status": "DRAFT",
                   "course_limit_seconds": int(plan["course_limit_seconds"]),
                   "interaction_buffer_seconds": int(plan.get("interaction_buffer_seconds", 0)),
                   "hard_limit": bool(plan.get("hard_limit")), "topics": self._topics_for_save(plan["topics"])}
        if changes["description"] is None:
            del changes["description"]
        try:
            ddb.transact([self._update_op(cur, changes, remove=["approved_at", "approved_by"])])
        except ConditionFailed:
            fresh = self._plan_item(plan_id)
            if fresh.status in IMMUTABLE:
                raise AuthoringError(409, "PLAN_IMMUTABLE", "published plans are immutable; create a new version first") from None
            raise AuthoringError(409, "REVISION_CONFLICT", "the plan changed since you read it",
                                 {"current_revision": fresh.revision}) from None
        return self.get_plan(plan_id)

    @staticmethod
    def _structural(plan: dict) -> None:
        errors = [e for e in authoring.validate_plan(plan)["errors"] if "exceeds the" not in e]
        if errors:
            raise AuthoringError(422, "INVALID_PLAN", "; ".join(errors))

    def create_plan(self, body: dict, actor: str = "admin") -> dict:
        candidate = {**body, "topics": [{**t, "ordinal": i} for i, t in enumerate(body.get("topics", []))]}
        self._structural(candidate)
        slug = re.sub(r"[^a-z0-9]+", "-", body["title"].lower()).strip("-")[:40] or "plan"
        key = body.get("plan_key") or f"{slug}-{secrets.token_hex(3)}"
        _ids(key, actor)
        plan_id, at = str(uuid4()), core.now()
        item = self._new_plan_item(plan_id, key, 1, None, {**candidate, "title": body["title"]}, actor, at)
        ops = [typed.tx_put(item, ddb.NOT_EXISTS),
               typed.tx_put(M.PlankeyCounterItem.from_item({"PK": f"PLANKEY#{key}", "SK": "COUNTER", "type": "PLANKEY_COUNTER",
                                                            "plan_key": key, "max_version": 1}), ddb.NOT_EXISTS,
                            AuthoringError(409, "PLAN_KEY_EXISTS", f"plan_key {key!r} is already used")),
               typed.tx_put(self._editable(key, plan_id, 1), ddb.NOT_EXISTS)]
        ddb.transact(ops)
        return self.get_plan(plan_id)

    @staticmethod
    def _editable(key: str, plan_id: str, version: int) -> M.PlankeyEditableItem:
        return M.PlankeyEditableItem.from_item({"PK": f"PLANKEY#{key}", "SK": "EDITABLE", "type": "PLANKEY_EDITABLE",
                                                "plan_key": key, "plan_id": plan_id, "version": version})

    def _new_plan_item(self, plan_id: str, key: str, version: int, parent: str | None, src: dict, actor: str,
                       at: dt.datetime) -> M.PlanItem:
        return M.PlanItem.from_item(ddb.encode_item({
            "PK": f"PLAN#{plan_id}", "SK": "META", "type": "PLAN", "GSI1PK": f"PLANKEY#{key}", "GSI1SK": f"V#{version:06d}",
            "GSI2PK": "PLANS", "GSI2SK": f"{_iso(at)}#{plan_id}", "plan_id": plan_id, "plan_key": key, "version": version,
            "parent_plan_id": parent, "title": src["title"], "description": src.get("description"), "status": "DRAFT",
            "course_limit_seconds": int(src["course_limit_seconds"]),
            "interaction_buffer_seconds": int(src.get("interaction_buffer_seconds", 0)), "hard_limit": bool(src.get("hard_limit", False)),
            "topics": self._topics_for_save([{**t, "topic_id": None} for t in src["topics"]]), "revision": 1, "session_count": 0,
            "created_by": actor, "created_at": at, "updated_at": at}))

    def update_plan(self, plan_id: str, body: dict, expected_revision: int | None = None) -> dict:
        def mutate(plan: dict) -> dict:
            for key in ("title", "description", "course_limit_seconds", "interaction_buffer_seconds", "hard_limit"):
                if body.get(key) is not None:
                    plan[key] = body[key]
            self._structural(plan)
            return plan
        return self._edit_plan(plan_id, mutate, expected_revision)

    def update_plan_topics(self, plan_id: str, topics: list[dict], expected_revision: int | None = None) -> dict:
        def mutate(plan: dict) -> dict:
            plan["topics"] = [{**t, "ordinal": i} for i, t in enumerate(topics)]
            self._structural(plan)
            return plan
        return self._edit_plan(plan_id, mutate, expected_revision)

    def update_plan_timing(self, plan_id: str, body: dict, expected_revision: int | None = None) -> dict:
        def mutate(plan: dict) -> dict:
            for key in ("course_limit_seconds", "interaction_buffer_seconds", "hard_limit"):
                if body.get(key) is not None:
                    plan[key] = body[key]
            for ordinal, secs in (body.get("topic_seconds") or {}).items():
                topic = authoring._find_topic(plan, int(ordinal))
                if topic is None:
                    raise AuthoringError(422, "INVALID_PLAN", f"topic ordinal {ordinal} not found")
                topic["planned_seconds"] = int(secs)
            self._structural(plan)
            return plan
        return self._edit_plan(plan_id, mutate, expected_revision)

    def approve_plan(self, plan_id: str, actor: str = "admin") -> dict:
        cur = self._plan_item(plan_id)
        if cur.status in IMMUTABLE:
            raise AuthoringError(409, "PLAN_IMMUTABLE", "published plans are immutable; create a new version first")
        if cur.status == "APPROVED":
            return self.get_plan(plan_id)
        result = authoring.validate_plan(self._plan_dict(cur))
        if not result["valid"]:
            raise AuthoringError(422, "INVALID_PLAN", "; ".join(result["errors"]), result)
        try:
            ddb.transact([self._update_op(cur, {"status": "APPROVED", "approved_at": core.now(), "approved_by": actor},
                                          status_in=("DRAFT",))])
        except ConditionFailed:
            raise AuthoringError(409, "REVISION_CONFLICT", "the plan changed while approving; retry") from None
        return self.get_plan(plan_id)

    def publish_plan(self, plan_id: str, actor: str = "admin") -> dict:
        cur = self._plan_item(plan_id)
        if cur.status != "APPROVED":
            raise AuthoringError(409, "NOT_APPROVED", "approve the plan before publishing")
        key, pk = cur.plan_key, f"PLANKEY#{cur.plan_key}"
        ops = [self._update_op(cur, {"status": "PUBLISHED", "published_at": core.now(), "published_by": actor}, status_in=("APPROVED",))]
        new_pointer = typed.tx_put(M.PlankeyPublishedItem.from_item({"PK": pk, "SK": "PUBLISHED", "type": "PLANKEY_PUBLISHED",
                                                                     "plan_key": key, "plan_id": plan_id, "version": cur.version}),
                                   None)
        previous = ddb.get_item(CTX, pk, "PUBLISHED")
        if previous is not None and previous["plan_id"] != plan_id:
            old = self._plan_item(previous["plan_id"])
            new_pointer.cond = cond("#plan_id = :prev", prev=previous["plan_id"])
            ops.append(self._update_op(old, {"status": "SUPERSEDED"}, status_in=("PUBLISHED",)))
        else:
            new_pointer.cond = ddb.NOT_EXISTS if previous is None else None
        ops.append(new_pointer)
        editable = ddb.get_item(CTX, pk, "EDITABLE")
        if editable is not None and editable["plan_id"] == plan_id:
            ops.append(ddb.Delete(CTX, pk, "EDITABLE", cond("#plan_id = :me", me=plan_id)))
        try:
            ddb.transact(ops)
        except ConditionFailed:
            raise AuthoringError(409, "REVISION_CONFLICT", "the plan changed while publishing; retry") from None
        return self.get_plan(plan_id)

    def _ensure_version(self, source: M.PlanItem, actor: str) -> M.PlanItem:
        """The editable version of ``source``'s key: the existing one, or the next version (UNIQUE(plan_key, version))."""
        pk = f"PLANKEY#{source.plan_key}"
        for _ in range(3):
            editable = ddb.get_item(CTX, pk, "EDITABLE")
            if editable is not None:
                return self._plan_item(editable["plan_id"])
            counter = ddb.get_item(CTX, pk, "COUNTER")
            current = int(counter["max_version"]) if counter else source.version
            new_id, at = str(uuid4()), core.now()
            item = self._new_plan_item(new_id, source.plan_key, current + 1, str(source.plan_id), self._plan_dict(source), actor, at)
            bump = (upd(pk, "COUNTER", {"max_version": current + 1}, version=False, where=cond("#max_version = :m", m=current))
                    if counter else typed.tx_put(M.PlankeyCounterItem.from_item(
                        {"PK": pk, "SK": "COUNTER", "type": "PLANKEY_COUNTER", "plan_key": source.plan_key, "max_version": current + 1}),
                        ddb.NOT_EXISTS))
            try:
                ddb.transact([bump, typed.tx_put(item, ddb.NOT_EXISTS),
                              typed.tx_put(self._editable(source.plan_key, new_id, current + 1), ddb.NOT_EXISTS)])
                return item
            except ConditionFailed:
                continue
        raise AuthoringError(409, "REVISION_CONFLICT", "another editor is creating a new version; retry")

    def new_plan_version(self, plan_id: str, actor: str = "admin") -> dict:
        return self.get_plan(str(self._ensure_version(self._plan_item(plan_id), actor).plan_id))

    def delete_plan(self, plan_id: str) -> dict:
        """Delete an unused draft (and its chats). Anything that was approved, published or run live is history."""
        cur = self._plan_item(plan_id)
        if cur.status != "DRAFT":
            raise AuthoringError(409, "PLAN_NOT_DRAFT", "only a draft plan can be deleted")
        if cur.session_count > 0:
            raise AuthoringError(409, "PLAN_IN_USE", "this plan has live sessions")
        chats = [r["PK"] for r in self._gsi1(f"PLAN#{plan_id}", "CHAT#", 200)]
        pk = f"PLANKEY#{cur.plan_key}"
        ops = [ddb.Delete(CTX, cur.PK, cur.SK, core.and_(cond("#status = :d", d="DRAFT"), cond("#session_count = :z", z=0)),
                          AuthoringError(409, "PLAN_IN_USE", "the plan changed; retry"))]
        editable = ddb.get_item(CTX, pk, "EDITABLE")
        if editable is not None and editable["plan_id"] == plan_id:
            ops.append(ddb.Delete(CTX, pk, "EDITABLE", cond("#plan_id = :me", me=plan_id)))
        if cur.version == 1:
            ops.append(ddb.Delete(CTX, pk, "COUNTER", cond("#max_version = :one", one=1)))
        try:
            ddb.transact(ops)
        except ConditionFailed:
            raise AuthoringError(409, "REVISION_CONFLICT", "the plan changed while deleting; retry") from None
        for chat in chats:
            keys = [(r["PK"], r["SK"]) for r in core.partition(chat, None)]
            for i in range(0, len(keys), 100):
                ddb.transact([ddb.Delete(CTX, p, s) for p, s in keys[i:i + 100]])
        return {"plan_id": plan_id, "deleted": True, "chats_deleted": len(chats)}

    # ------------------------------------------------------------------ lists
    @staticmethod
    def _gsi1(pk: str, prefix: str, limit: int, forward: bool = False) -> list[dict]:
        return ddb.query_page(CTX, pk, index="GSI1", sk_begins=prefix, forward=forward, limit=limit)["items"]

    def list_plans(self, limit: int = 100, *, status: str | None = None, q: str | None = None,
                   plan_key: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        keep = lambda r: (not status or r.get("status") == status) and (not q or q.lower() in (r.get("title") or "").lower())  # noqa: E731
        rows: list[dict] = []
        if plan_key:
            rows = [r for r in self._gsi1(f"PLANKEY#{plan_key}", "V#", 200) if keep(r)]
        else:
            token = None
            while len(rows) < limit:
                page = ddb.query_page(CTX, "PLANS", index="GSI2", forward=False, limit=200, next_token=token)
                rows += [r for r in page["items"] if keep(r)]
                token = page["next_token"]
                if not token:
                    break
        full = {r["PK"]: r for r in ddb.batch_get(CTX, [(r["PK"], "META") for r in rows[:limit]], consistent=True)}
        out = []
        for r in rows[:limit]:
            if r["PK"] in full:
                plan = self._plan_dict(M.PlanItem.from_item(full[r["PK"]]))
                plan["topic_count"] = len(plan.pop("topics"))
                out.append(plan)
        return core.jsonable(out)

    def list_plan_sessions(self, plan_id: str) -> list[dict]:
        self._plan_item(plan_id)
        sids = [r["PK"].split("#", 1)[1] for r in self._gsi1(f"PLAN#{plan_id}", "LIVE#", 200)]
        metas = {r["live_session_id"]: r for r in ddb.batch_get(CTX, [(core.spk(s), "META") for s in sids], consistent=True)}
        return [self._summary(M.SessionItem.from_item(metas[s])) for s in sids if s in metas]

    # ------------------------------------------------------------------ admin chat
    def _chat_item(self, chat_id: str) -> M.ChatItem:
        item = typed.get(M.ChatItem, f"CHAT#{chat_id}", "META", consistent=True) if chat_id and "#" not in chat_id else None
        if item is None:
            raise _not_found("chat session")
        return item

    @staticmethod
    def _msg_dict(m: M.MsgItem) -> dict:
        return {"message_id": m.message_id, "role": m.role, "content": m.resolve("content"),
                "patch_id": str(m.patch_id) if m.patch_id else None, "created_at": m.created_at}

    @staticmethod
    def _patch_dict(p: M.PatchItem) -> dict:
        return {"patch_id": str(p.patch_id), "plan_id": str(p.plan_id), "plan_revision": p.plan_revision, "summary": p.summary,
                "operations": p.resolve("operations"), "impact": p.resolve("impact"), "validation": p.resolve("validation"),
                "proposer": p.proposer, "status": p.status, "result_plan_id": str(p.result_plan_id) if p.result_plan_id else None,
                "decided_by": p.decided_by, "decided_at": p.decided_at, "created_at": p.created_at}

    def create_chat(self, plan_id: str, actor: str = "admin") -> dict:
        _ids(actor)
        self._plan_item(plan_id)
        chat_id, at = str(uuid4()), core.now()
        item = M.ChatItem.from_item(ddb.encode_item({
            "PK": f"CHAT#{chat_id}", "SK": "META", "type": "CHAT", "chat_session_id": chat_id, "plan_id": plan_id, "actor": actor,
            "last_message_seq": 0, "created_at": at, "version": 1, "GSI1PK": f"PLAN#{plan_id}", "GSI1SK": f"CHAT#{_iso(at)}#{chat_id}"}))
        ddb.transact([typed.tx_put(item, ddb.NOT_EXISTS),
                      ddb.Check(CTX, f"PLAN#{plan_id}", "META", ddb.EXISTS, _not_found("presentation plan"))])
        return self.get_chat(chat_id)

    def get_chat(self, chat_id: str) -> dict:
        chat = self._chat_item(chat_id)
        items = core.parse(core.partition(chat.PK, None))
        messages = sorted((i for i in items if i.type == "MSG"), key=lambda m: m.message_id)
        patches = sorted((i for i in items if i.type == "PATCH"), key=lambda p: p.created_at)
        return core.jsonable({"chat_session_id": str(chat.chat_session_id), "plan_id": str(chat.plan_id), "actor": chat.actor,
                              "created_at": chat.created_at, "messages": [self._msg_dict(m) for m in messages],
                              "patches": [self._patch_dict(p) for p in patches]})

    def list_patches(self, chat_id: str) -> list[dict]:
        chat = self._chat_item(chat_id)
        return core.jsonable([self._patch_dict(p) for p in sorted(core.parse(core.partition(chat.PK, "PATCH#")),
                                                                  key=lambda p: p.created_at)])

    def list_chat_messages(self, chat_id: str, after_id: int = 0, limit: int = 200) -> list[dict]:
        chat = self._chat_item(chat_id)
        page = ddb.query_page(CTX, chat.PK, sk_between=(f"MSG#{int(after_id) + 1:012d}", "MSG#999999999999"),
                              limit=max(1, min(int(limit), 200)), consistent=True)
        return core.jsonable([self._msg_dict(M.MsgItem.from_item(r)) for r in page["items"]])

    def list_plan_chats(self, plan_id: str) -> list[dict]:
        self._plan_item(plan_id)
        pks = [r["PK"] for r in self._gsi1(f"PLAN#{plan_id}", "CHAT#", 200)]
        found = ddb.batch_get(CTX, [(pk, "META") for pk in pks], consistent=True)
        return core.jsonable([{"chat_session_id": r["chat_session_id"], "plan_id": r["plan_id"], "actor": r["actor"],
                               "created_at": r["created_at"]} for r in found])

    def _msg(self, chat: M.ChatItem, n: int, role: str, content: str, patch_id: str | None, at: dt.datetime) -> ddb.TxOp:
        return typed.tx_put(M.MsgItem.from_item(ddb.encode_item({
            "PK": chat.PK, "SK": f"MSG#{n:012d}", "type": "MSG", "chat_session_id": str(chat.chat_session_id), "message_id": n,
            "role": role, "content": content, "patch_id": patch_id, "created_at": at})), ddb.NOT_EXISTS)

    def _patch_item(self, chat: M.ChatItem, plan: dict, revision: int, ops: list[dict], summary: str, proposer: str,
                    at: dt.datetime) -> M.PatchItem:
        after = authoring.apply_operations(plan, ops)
        impact = authoring.patch_impact(plan, after)
        return M.PatchItem.from_item(ddb.encode_item({
            "PK": chat.PK, "SK": f"PATCH#{(pid := str(uuid4()))}", "type": "PATCH", "chat_session_id": str(chat.chat_session_id),
            "patch_id": pid, "plan_id": plan["plan_id"], "plan_revision": revision, "summary": summary, "operations": core.jsonable(ops),
            "impact": core.jsonable(impact), "validation": {"valid": impact["valid"], "errors": impact["errors"],
                                                            "warnings": impact["warnings"]},
            "proposer": proposer, "status": "PROPOSED", "created_at": at, "version": 1}))

    def _chat_commit(self, chat: M.ChatItem, ops: list[ddb.TxOp], added: int, plan_id: str | None = None) -> None:
        changes: dict[str, Any] = {"last_message_seq": chat.last_message_seq + added}
        if plan_id:
            changes.update({"plan_id": plan_id, "GSI1PK": f"PLAN#{plan_id}"})
        guard = upd(chat.PK, chat.SK, changes, where=cond("#last_message_seq = :m", m=chat.last_message_seq))
        try:
            ddb.transact([guard, *ops])
        except ConditionFailed:
            raise AuthoringError(409, "CHAT_BUSY", "the chat changed while saving; retry") from None

    def post_chat_message(self, chat_id: str, content: str,
                          llm_parser: Callable[[str, dict], list[dict]] | None = None) -> dict:
        chat = self._chat_item(chat_id)
        plan_item = self._plan_item(str(chat.plan_id))
        plan, at = self._plan_dict(plan_item), core.now()
        ops, summary = authoring.parse_admin_message(content, plan)
        proposer = "DETERMINISTIC_PARSER"
        if not ops and llm_parser is not None:
            try:
                ops = llm_parser(content, plan) or []
                summary = "; ".join(authoring._describe(op, plan) for op in ops) if ops else summary
                proposer = "LLM_PARSER"
            except Exception:  # noqa: BLE001 - the deterministic reply stands
                ops = []
        patch = None
        if ops:
            try:
                patch = self._patch_item(chat, plan, plan_item.revision, ops, summary, proposer, at)
                reply = f"Proposed change: {summary}. Review the impact and Apply, Modify, Reject or ask for an alternative."
            except AuthoringError as exc:
                reply = f"I understood that as “{summary}” but it is not valid: {exc}"
        else:
            reply = summary
        m = chat.last_message_seq
        writes = [self._msg(chat, m + 1, "ADMIN", content[:4000], None, at),
                  self._msg(chat, m + 2, "ASSISTANT", reply, str(patch.patch_id) if patch else None, at)]
        if patch:
            writes.append(typed.tx_put(patch, ddb.NOT_EXISTS))
        self._chat_commit(chat, writes, 2)
        return self.get_chat(chat_id)

    def decide_patch(self, chat_id: str, patch_id: str, action: str, actor: str = "admin",
                     operations: list[dict] | None = None) -> dict:
        chat = self._chat_item(chat_id)
        patch = typed.get(M.PatchItem, chat.PK, f"PATCH#{patch_id}", consistent=True) if "#" not in patch_id else None
        if patch is None:
            raise _not_found("patch")
        if patch.status != "PROPOSED":
            raise AuthoringError(409, "PATCH_DECIDED", f"patch is already {patch.status}")
        plan_item = self._plan_item(str(patch.plan_id))
        plan, at, m = self._plan_dict(plan_item), core.now(), chat.last_message_seq
        def decide(status: str, remove: list[str] | None = None, **more: Any) -> ddb.TxOp:
            return upd(patch.PK, patch.SK, {"status": status, "decided_by": actor, "decided_at": at, **more}, remove=remove or [],
                       where=cond("#status = :p", p="PROPOSED"))

        writes: list[ddb.TxOp] = []
        result_plan: str | None = None
        if action == "REJECT":
            writes += [decide("REJECTED"), self._msg(chat, m + 1, "SYSTEM", "Patch rejected; the plan is unchanged.", patch_id, at)]
            added = 1
        elif action == "ASK_FOR_ALTERNATIVE":
            alt = authoring.alternative_operations(plan, patch.resolve("operations"))
            writes.append(decide("SUPERSEDED"))
            if alt:
                summary = "; ".join(authoring._describe(op, plan) for op in alt)
                new = self._patch_item(chat, plan, plan_item.revision, alt, summary, "DETERMINISTIC_ALTERNATIVE", at)
                note = f"Alternative: {summary} (keeps the total within budget by using optional topics)."
                writes += [typed.tx_put(new, ddb.NOT_EXISTS), self._msg(chat, m + 1, "ASSISTANT", note, str(new.patch_id), at)]
            else:
                note = "No budget-neutral alternative is available (no optional topics to borrow time from)."
                writes.append(self._msg(chat, m + 1, "SYSTEM", note, patch_id, at))
            added = 1
        elif action in ("APPLY", "MODIFY"):
            ops = operations if action == "MODIFY" else patch.resolve("operations")
            if action == "MODIFY" and not ops:
                raise AuthoringError(422, "INVALID_PATCH", "MODIFY needs replacement operations")
            target, via_new_version = plan_item, False
            if plan_item.status in IMMUTABLE:
                target, via_new_version = self._ensure_version(plan_item, actor), True
            elif patch.plan_revision != plan_item.revision:
                raise AuthoringError(409, "PATCH_STALE", "the plan changed after this patch was proposed; ask for a new proposal",
                                     {"patch_revision": patch.plan_revision, "current_revision": plan_item.revision})
            updated = authoring.apply_operations(self._plan_dict(target), ops)
            check = authoring.validate_plan(updated)
            if not check["valid"]:
                raise AuthoringError(422, "INVALID_PLAN", "; ".join(check["errors"]), check)
            changes = {"title": updated["title"], "status": "DRAFT", "course_limit_seconds": int(updated["course_limit_seconds"]),
                       "interaction_buffer_seconds": int(updated.get("interaction_buffer_seconds", 0)),
                       "hard_limit": bool(updated.get("hard_limit")), "topics": self._topics_for_save(updated["topics"])}
            result_plan = str(target.plan_id)
            note = (f"Applied to plan version {target.version} (draft)."
                    + (" The published version is unchanged." if via_new_version else ""))
            writes += [self._update_op(target, changes, remove=["approved_at", "approved_by"]),
                       decide("APPLIED", ["operations_ref"], operations=core.jsonable(ops), result_plan_id=result_plan),
                       self._msg(chat, m + 1, "SYSTEM", note, patch_id, at)]
            added = 1
        else:
            raise AuthoringError(422, "INVALID_ACTION", "action must be APPLY, REJECT, MODIFY or ASK_FOR_ALTERNATIVE")
        self._chat_commit(chat, writes, added, result_plan if result_plan and result_plan != str(chat.plan_id) else None)
        return self.get_chat(chat_id)
