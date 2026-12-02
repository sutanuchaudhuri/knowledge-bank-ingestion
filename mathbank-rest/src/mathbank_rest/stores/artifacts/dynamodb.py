"""``artifacts`` store on DynamoDB (``mb-artifacts``), requirement 70 C4 and requirement 71 WP8.

Items:

* ``ARTREQ``   ``STUDENT#<sid>`` (learner) or ``STAFF#ARTIFACTS`` / ``ARTREQ#<created>#<rid>``; GSI1 ``ARTREQ#<rid>`` (lookup by id),
               GSI2 ``ARTREQ#STATUS#<status>`` (staff queue). A student's partition key comes from the token, so another
               student's request id is not found.
* ``BUNDLE``   ``BUNDLE#<bid>`` / ``META``: display fields, the embedded asset descriptors (bytes stay in the private object
               store), lineage, ``source_spec`` (the frozen plan), ``embedding`` coordinates (the vector itself lives in S3 Vectors);
               GSI1 ``BUNDLE#<status>#<subject>`` for browsing.
* ``BUNDLETAG`` ``BUNDLE#<bid>`` / ``TAG#<type>#<tag>``; GSI2 ``TAG#<type>#<tag>`` / ``<status>#<created>#<bid>``. Written after the
               bundle transaction (a derived projection: a crash leaves tags stale, never the bundle).
* ``UNIQUE``   one bundle per request, one bundle per (root, version).
* ``VALIDATION`` append-only history, ``AUDIT`` staff mutations (written in the same transaction as the change).

Generation commits request status, bundle, both sentinels, the parent's ``child_count``, the validation and the audit in one
transaction. Learners see only PUBLISHED bundles; the staff-only operations answer ``ADMIN_REQUIRED``. Search hits from S3 Vectors are
rechecked against the bundle (status for the viewer, live ``search_text_sha256``). Nothing here scans.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import uuid
from typing import Any
from uuid import UUID, uuid5

from mathbank_rest import artifact_runtime as runtime
from mathbank_rest import artifact_vectors, object_store
from mathbank_rest.artifact_runtime import ArtifactError
from mathbank_rest.models.manual.artifacts import (
    ArtifactsArtreq,
    ArtifactsAudit,
    ArtifactsBundle,
    ArtifactsBundletag,
    ArtifactsUnique,
    ArtifactsValidation,
)
from mathbank_rest.models.manual.wp8_projections import ArtifactRequestRow, ArtifactTagRow
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import ConditionFailed
from mathbank_rest.vector_catalog import Family

LOG = logging.getLogger("mathbank_rest.stores.artifacts")

CTX = "artifacts"
STAFF_PK = "STAFF#ARTIFACTS"
REQUEST_STATUSES = ("REQUESTED", "GENERATED", "REJECTED", "FAILED")
BUNDLE_STATUSES = ("DRAFT", "PUBLISHED", "RETIRED")
SUBJECTS = ("GEOMETRY", "ALGEBRA", "COMBINATORICS", "NUMBER_THEORY")
ANNOTATION_PROFILE = "step_annotations_v1"
BROWSE_CAP = 600                       # candidates read for one browse / lexical search; the catalogue is small
CHUNK = 90


class _Raced(ConditionFailed):
    """A transaction condition on the request or bundle failed: somebody else changed it first."""


def _enc(v: Any) -> Any:
    return ddb.encode(v)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _bucket() -> str:
    try:
        return object_store._config()["MATHBANK_OBJECT_BUCKET"] or "mathbank-runtime"
    except Exception:  # noqa: BLE001
        return "mathbank-runtime"


def _admin_only(actor: dict, what: str) -> None:
    if actor["role"] != "ADMIN":
        raise ArtifactError("ADMIN_REQUIRED", f"only staff may {what}", 403)


def _actor_name(actor: dict) -> str:
    return str(actor.get("actor_id") or actor.get("student_id") or "admin")


def _audit(actor: dict, action: str, target: str, *, before: Any = None, after: Any = None) -> ddb.TxOp:
    now = ddb.now_iso()
    item = ArtifactsAudit(PK=f"AUDIT#ARTIFACTS#{now[:4]}{now[5:7]}", SK=f"{now}#{uuid.uuid4()}", action=action, actor=_actor_name(actor),
                          target=target, before_sha256=None if before is None else _digest(before),
                          after_sha256=None if after is None else _digest(after))
    return typed.tx_put(item, ddb.NOT_EXISTS, label="audit")


def _bundle_keys(status: str, subject: str, created: str, bid: Any) -> dict:
    return {"GSI1PK": f"BUNDLE#{status}#{subject}", "GSI1SK": f"{created}#{bid}"}


def _request_dict(r: ArtifactsArtreq) -> dict:
    return {"artifact_request_id": str(r.artifact_request_id), "owner_student_id": None if r.owner_student_id is None else str(r.owner_student_id),
            "created_by": r.created_by, "request_source": r.request_source, "subject": r.subject, "topic": r.topic,
            "subtopic": r.subtopic, "goal_type": r.goal_type,
            "linked_problem_id": None if r.linked_problem_id is None else str(r.linked_problem_id),
            "linked_solution_step_id": r.linked_solution_step_id, "spec": r.resolve("spec"), "status": r.status,
            "status_reason": r.status_reason, "bundle_id": None if r.bundle_id is None else str(r.bundle_id),
            "decided_by": r.decided_by, "decided_at": None if r.decided_at is None else _enc(r.decided_at),
            "created_at": _enc(r.created_at)}


def _bundle_dict(b: ArtifactsBundle) -> dict:
    """The learner-visible bundle: the PostgreSQL row's columns, never the frozen source spec, owner or object keys."""
    return {"artifact_bundle_id": str(b.artifact_bundle_id), "artifact_request_id": str(b.artifact_request_id),
            "parent_bundle_id": None if b.parent_bundle_id is None else str(b.parent_bundle_id), "subject": b.subject,
            "topic": b.topic, "subtopic": b.subtopic, "title": b.title, "summary": b.summary, "difficulty_band": b.difficulty_band,
            "grade_band": b.grade_band, "status": b.status, "review_state": "VALIDATED" if b.status == "DRAFT" else "APPROVED",
            "created_by_agent": b.generated_by, "rule_profile_id": b.rule_profile_id, "annotation_profile_id": b.annotation_profile_id,
            "search_text": b.resolve("search_text"), "metadata": b.resolve("metadata"), "created_at": _enc(b.created_at),
            "published_at": None if b.published_at is None else _enc(b.published_at), "version": b.bundle_version,
            "search_text_sha256": b.search_text_sha256}


def _asset_dict(a: Any, bundle_id: Any) -> dict:
    return {"artifact_asset_id": str(a.artifact_asset_id), "artifact_bundle_id": str(bundle_id), "asset_type": a.asset_type,
            "mime_type": a.mime_type, "sha256": a.sha256, "size_bytes": a.size_bytes, "render_format": a.render_format,
            "width": a.width, "height": a.height, "element_ids": list(a.element_ids), "created_at": _enc(a.created_at)}


def _tokens(value: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", value.lower()))


class DynamoDBArtifactsStore:
    backend = "dynamodb"

    # ------------------------------------------------------------------ requests

    def _problem_exists(self, problem_id: Any) -> bool:
        from mathbank_rest.models.ddb.content import ContentProblem

        return bool(typed.query(ContentProblem, f"PID#{problem_id}", index="GSI1", limit=1).items)

    def create_request(self, plan: Any, actor: dict) -> dict:
        report = runtime.validate_plan(plan)
        if not report["valid"]:
            raise ArtifactError("INVALID_ARTIFACT_PLAN", "; ".join(report["errors"]))
        if plan.linked_problem_id and not self._problem_exists(plan.linked_problem_id):
            raise ArtifactError("INVALID_PROBLEM_REFERENCE", "linked problem does not exist")
        rid, now = uuid.uuid4(), dt.datetime.now(dt.UTC)
        created, spec = _enc(now), plan.model_dump(mode="json")
        owner = actor["student_id"]
        item = ArtifactsArtreq(
            PK=ddb.student_pk(owner) if owner else STAFF_PK, SK=f"ARTREQ#{created}#{rid}", version=1, GSI1PK=f"ARTREQ#{rid}", GSI1SK="META",
            GSI2PK="ARTREQ#STATUS#REQUESTED", GSI2SK=f"{created}#{rid}", artifact_request_id=rid, created_at=now,
            created_by=str(owner or actor.get("actor_id") or "admin"), goal_type=plan.goal_type, linked_problem_id=plan.linked_problem_id,
            linked_solution_step_id=plan.linked_solution_step_id, owner_student_id=owner, request_source=plan.request_source,
            spec=spec, spec_sha256=_digest(spec), status="REQUESTED", subject=plan.subject, subtopic=plan.subtopic, topic=plan.topic)
        typed.put_new(item)
        return _request_dict(item)

    def _find_request(self, request_id: Any) -> ArtifactsArtreq | None:
        page = typed.query(ArtifactsArtreq, f"ARTREQ#{request_id}", index="GSI1", limit=1)
        return typed.get(ArtifactsArtreq, page.items[0].PK, page.items[0].SK) if page.items else None

    def _request(self, request_id: Any, actor: dict) -> ArtifactsArtreq:
        found = self._find_request(request_id)
        if found is None or (actor["role"] != "ADMIN" and found.PK != ddb.student_pk(actor["student_id"])):
            raise ArtifactError("REQUEST_NOT_FOUND", "request not found", 404)
        return found

    def get_request(self, request_id: Any, actor: dict) -> dict:
        return _request_dict(self._request(request_id, actor))

    def list_requests(self, actor: dict, limit: int, offset: int) -> dict:
        if actor["role"] == "ADMIN":
            raise ArtifactError("STUDENT_REQUIRED", "use /v1/admin/artifacts/requests for the staff queue", 403)
        want, rows, token = offset + limit + 1, [], None
        while len(rows) < want:
            page = typed.query(ArtifactsArtreq, ddb.student_pk(actor["student_id"]), sk_begins="ARTREQ#", forward=False,
                               limit=min(200, want - len(rows)), next_token=token)
            rows += page.items
            token = page.next_token
            if token is None:
                break
        return {"items": [_request_dict(r) for r in rows[offset:offset + limit]], "has_more": len(rows) > offset + limit}

    def list_admin_requests(self, actor: dict, *, status: str | None, subject: str | None, owner_student_id: str | None,
                            limit: int, offset: int) -> dict:
        _admin_only(actor, "read the request queue")
        rows: list[tuple[str, ArtifactRequestRow]] = []
        for st in ([status] if status else REQUEST_STATUSES):
            token, read = None, 0
            while read < BROWSE_CAP:
                page = typed.query(ArtifactRequestRow, f"ARTREQ#STATUS#{st}", index="GSI2", forward=False, limit=200, next_token=token)
                rows += [(r.GSI2SK or "", r) for r in page.items]
                read += len(page.items)
                token = page.next_token
                if token is None:
                    break
        rows.sort(key=lambda x: x[0], reverse=True)
        out = []
        for key, r in rows:
            created, _, rid = key.partition("#")
            if (subject and r.subject != subject) or (owner_student_id and str(r.owner_student_id) != str(owner_student_id)):
                continue
            out.append({"artifact_request_id": rid, "created_at": created, "subject": r.subject, "topic": r.topic, "status": r.status,
                        "owner_student_id": None if r.owner_student_id is None else str(r.owner_student_id)})
        return {"items": out[offset:offset + limit], "has_more": len(out) > offset + limit}

    def reject_request(self, request_id: Any, reason: str, actor: dict) -> dict:
        _admin_only(actor, "reject requests")
        req = self._request(request_id, actor)
        if req.status != "REQUESTED":
            raise ArtifactError("REQUEST_NOT_REJECTABLE", f"request is {req.status}", 409)
        now = ddb.now_iso()
        raced = _Raced("request changed", op="request")
        ddb.transact([
            ddb.Update(CTX, req.PK, req.SK,
                       "SET #st = :rej, #why = :why, #by = :by, #at = :now, #g2 = :g2, #ver = #ver + :one, #upd = :now",
                       names={"#st": "status", "#why": "status_reason", "#by": "decided_by", "#at": "decided_at", "#g2": "GSI2PK",
                              "#ver": "version", "#upd": "updated_at"},
                       values={":rej": "REJECTED", ":why": reason, ":by": _actor_name(actor), ":now": now, ":g2": "ARTREQ#STATUS#REJECTED",
                               ":one": 1, ":req": "REQUESTED", ":v": req.version},
                       cond=ddb.Cond("#st = :req AND #ver = :v"), conflict=raced, label="request"),
            _audit(actor, "REJECT_REQUEST", str(request_id), before={"status": "REQUESTED"}, after={"status": "REJECTED", "reason": reason})])
        return self.get_request(request_id, actor)

    # ------------------------------------------------------------------ bundles

    def _bundle(self, bundle_id: Any, actor: dict) -> ArtifactsBundle:
        b = typed.get(ArtifactsBundle, f"BUNDLE#{bundle_id}", "META")
        if b is None or (actor["role"] != "ADMIN" and b.status != "PUBLISHED"):
            raise ArtifactError("BUNDLE_NOT_FOUND", "published bundle not found", 404)
        return b

    def get_bundle(self, bundle_id: Any, actor: dict) -> dict:
        return _bundle_dict(self._bundle(bundle_id, actor))

    def list_assets(self, bundle_id: Any, actor: dict) -> list[dict]:
        b = self._bundle(bundle_id, actor)
        return sorted((_asset_dict(a, bundle_id) for a in b.resolve("assets") or []), key=lambda a: a["asset_type"])

    def _read_asset(self, a: Any) -> bytes:
        try:
            data = object_store.read_bytes(a.object_key)
        except (OSError, ValueError):
            raise ArtifactError("ASSET_UNAVAILABLE", "private asset unavailable", 503) from None
        if hashlib.sha256(data).hexdigest() != a.sha256 or len(data) != a.size_bytes:
            raise ArtifactError("ASSET_INTEGRITY_FAILED", "private asset integrity failed", 503)
        return data

    def get_asset_bytes(self, bundle_id: Any, asset_id: Any, actor: dict) -> tuple[dict, bytes]:
        b = self._bundle(bundle_id, actor)
        a = next((x for x in b.resolve("assets") or [] if str(x.artifact_asset_id) == str(asset_id)), None)
        if a is None:
            raise ArtifactError("ASSET_NOT_FOUND", "asset not found", 404)
        return _asset_dict(a, bundle_id), self._read_asset(a)

    def get_frames(self, bundle_id: Any, actor: dict) -> dict:
        b = self._bundle(bundle_id, actor)
        if b.manifest_asset_id is None:
            raise ArtifactError("FRAMES_NOT_FOUND", "frame sequence not found", 404)
        _, data = self.get_asset_bytes(bundle_id, b.manifest_asset_id, actor)
        manifest = json.loads(data)
        for frame in manifest["frames"]:
            frame["content_path"] = f"/v1/artifacts/bundles/{bundle_id}/frames/{frame['ordinal']}/content"
        return manifest

    def get_frame_svg(self, bundle_id: Any, ordinal: int, actor: dict) -> bytes:
        """Render validated declarative overlays without executing browser code or a TeX renderer."""
        b = self._bundle(bundle_id, actor)
        manifest = self.get_frames(bundle_id, actor)
        for frame in manifest["frames"]:
            frame.pop("content_path", None)
        if not 0 <= ordinal < len(manifest["frames"]):
            raise ArtifactError("FRAME_NOT_FOUND", "frame ordinal not found", 404)
        plan = runtime.ArtifactPlan.model_validate(b.resolve("source_spec"))
        expected = runtime.generate(plan, UUID(str(bundle_id)))
        if manifest != expected["manifest"]:
            raise ArtifactError("FRAME_INTEGRITY_FAILED", "stored frame manifest differs from validated source", 503)
        _, data = self.get_asset_bytes(bundle_id, UUID(manifest["base_asset_id"]), actor)
        if data != expected["assets"][0]["data"] or runtime.svg_errors(data):
            raise ArtifactError("FRAME_INTEGRITY_FAILED", "base SVG differs from validated source", 503)
        return runtime.render_generated_frame(plan, expected, ordinal)

    def _record_validation(self, bundle_id: Any, report: dict, actor: dict) -> None:
        now = dt.datetime.now(dt.UTC)
        vid = uuid.uuid4()
        typed.put_new(ArtifactsValidation(
            PK=f"BUNDLE#{bundle_id}", SK=f"VALIDATION#{_enc(now)}#{vid}", artifact_bundle_id=UUID(str(bundle_id)), created_at=now,
            report=report, valid=bool(report["valid"]), validation_result_id=vid, validator_version=runtime.VERSION,
            actor=_actor_name(actor)))

    def validate_bundle(self, bundle_id: Any, actor: dict) -> dict:
        b = self._bundle(bundle_id, actor)
        plan = runtime.ArtifactPlan.model_validate(b.resolve("source_spec"))
        report = runtime.validate_plan(plan)
        expected = runtime.generate(plan, UUID(str(bundle_id)))
        assets = list(b.resolve("assets") or [])
        known = {str(a["artifact_asset_id"]): a for a in expected["assets"]}
        if {str(a.artifact_asset_id) for a in assets} != set(known):
            report["errors"].append("missing or unexpected bundle assets")
        for a in assets:
            data = self._read_asset(a)
            want = known.get(str(a.artifact_asset_id))
            if want is None or data != want["data"] or any(
                    getattr(a, k) != want[k] for k in ("asset_type", "render_format", "mime_type")) or list(a.element_ids) != list(want["element_ids"]):
                report["errors"].append("stored artifact differs from validated declarative source")
            if a.render_format == "SVG":
                report["errors"].extend(runtime.svg_errors(data))
            if a.render_format == "LATEX":
                report["errors"].extend(runtime.latex_errors(data.decode()))
        report["valid"] = not report["errors"]
        if actor["role"] == "ADMIN":
            self._record_validation(bundle_id, report, actor)
        return report

    # ------------------------------------------------------------------ generation

    def generate_request(self, request_id: Any, actor: dict, publish: bool = False) -> dict:
        _admin_only(actor, "generate reusable bundles")
        req = self._request(request_id, actor)
        if req.status == "GENERATED":
            return self._existing_bundle(req, actor, publish)
        if req.status != "REQUESTED":
            raise ArtifactError("REQUEST_NOT_GENERATABLE", f"request is {req.status}", 409)
        plan = runtime.ArtifactPlan.model_validate(req.resolve("spec"))
        parent = None
        if plan.parent_bundle_id:
            parent = typed.get(ArtifactsBundle, f"BUNDLE#{plan.parent_bundle_id}", "META")
            if parent is None or parent.status == "RETIRED":
                raise ArtifactError("INVALID_LINEAGE", "parent bundle must exist and not be retired")
            if parent.subject != plan.subject:
                raise ArtifactError("INVALID_LINEAGE", "parent bundle subject must match")
        version = 1 if parent is None else parent.bundle_version + 1
        output = runtime.generate(plan)
        bid = UUID(output["artifact_bundle_id"])
        keys: list[str] = []
        try:
            ddb.transact(self._generation_ops(req, plan, output, bid, parent, version, publish, actor, keys))
        except Exception as exc:
            for key in keys:
                try:
                    object_store.delete_object(key)
                except OSError:
                    LOG.warning("generated object cleanup failed")
            if isinstance(exc, _Raced):
                again = self._find_request(request_id)
                if again is not None and again.status == "GENERATED":
                    return self._existing_bundle(again, actor, publish)
            raise
        bundle = typed.require(ArtifactsBundle, f"BUNDLE#{bid}", "META")
        self._sync_tags(bundle)
        return _bundle_dict(bundle)

    def _existing_bundle(self, req: ArtifactsArtreq, actor: dict, publish: bool) -> dict:
        if req.bundle_id is None:
            raise ArtifactError("BUNDLE_UNAVAILABLE", "generated bundle missing", 503)
        return self.publish_bundle(req.bundle_id, actor) if publish else self.get_bundle(req.bundle_id, actor)

    def _generation_ops(self, req: ArtifactsArtreq, plan: Any, output: dict, bid: UUID, parent: ArtifactsBundle | None, version: int,
                        publish: bool, actor: dict, keys: list[str]) -> list[ddb.TxOp]:
        now = dt.datetime.now(dt.UTC)
        created, bucket = _enc(now), _bucket()
        assets = []
        for asset in output["assets"]:
            stored = object_store.put_bytes(asset["data"], asset["suffix"])
            keys.append(stored["object_key"])
            assets.append({"artifact_asset_id": asset["artifact_asset_id"], "asset_type": asset["asset_type"], "bucket": bucket,
                           "created_at": now, "element_ids": asset["element_ids"], "height": asset["height"],
                           "mime_type": asset["mime_type"], "object_key": stored["object_key"], "render_format": asset["render_format"],
                           "sha256": stored["sha256"], "size_bytes": stored["size_bytes"], "width": asset["width"]})
        manifest = output["manifest"]
        metadata = {
            "concept_ids": plan.concept_ids, "skill_ids": plan.skill_ids, "theorem_ids": plan.theorem_ids,
            "linked_problem_ids": [str(plan.linked_problem_id)] if plan.linked_problem_id else [],
            "linked_solution_step_ids": [plan.linked_solution_step_id] if plan.linked_solution_step_id else [],
            "step_count": len(manifest["frames"]), "overlay_count": len(output["overlays"]), "frame_count": len(manifest["frames"]),
            "has_latex": any(a["asset_type"] == "LATEX_CARD" for a in output["assets"]), "has_svg": True,
            "has_animation_manifest": True, "generator_version": runtime.VERSION}
        status = "PUBLISHED" if publish else "DRAFT"
        root = parent.root_bundle_id if parent is not None else bid
        spec = req.resolve("spec")
        bundle = ArtifactsBundle(
            PK=f"BUNDLE#{bid}", SK="META", version=1, **_bundle_keys(status, plan.subject, created, bid),
            annotation_profile_id=ANNOTATION_PROFILE, artifact_bundle_id=bid, artifact_request_id=req.artifact_request_id,
            asset_types=[a["asset_type"] for a in assets], assets=assets, bundle_version=version, child_count=0, created_at=now,
            difficulty_band=plan.difficulty_band, generated_by=runtime.VERSION, generator_version=runtime.VERSION,
            grade_band=plan.grade_band, manifest_asset_id=uuid5(bid, "manifest"),
            metadata=metadata, ordered_overlay_ids=[f["overlay_state_id"] for f in manifest["frames"]],
            owner_student_id=req.owner_student_id, parent_bundle_id=plan.parent_bundle_id, root_bundle_id=root,
            rule_profile_id=output["rule_profile_id"], search_text=output["search_text"],
            search_text_sha256=hashlib.sha256(output["search_text"].encode()).hexdigest(), source_spec=spec, source_spec_sha256=_digest(spec),
            status=status, subject=plan.subject, subtopic=plan.subtopic, summary=plan.summary,
            tags={"concept": sorted(set(plan.concept_ids)), "skill": sorted(set(plan.skill_ids)), "theorem": sorted(set(plan.theorem_ids))},
            title=plan.title, topic=plan.topic,
            **({"published_at": now, "published_by": _actor_name(actor)} if publish else {}))
        vid = uuid.uuid4()
        ops = [
            ddb.Update(CTX, req.PK, req.SK, "SET #st = :gen, #bid = :bid, #g2 = :g2, #ver = #ver + :one, #upd = :now",
                       names={"#st": "status", "#bid": "bundle_id", "#g2": "GSI2PK", "#ver": "version", "#upd": "updated_at"},
                       values={":gen": "GENERATED", ":bid": str(bid), ":g2": "ARTREQ#STATUS#GENERATED", ":one": 1, ":req": "REQUESTED",
                               ":v": req.version, ":now": ddb.now_iso()},
                       cond=ddb.Cond("#st = :req AND #ver = :v"), conflict=_Raced("request changed", op="request"), label="request"),
            typed.tx_put(bundle, ddb.NOT_EXISTS, label="bundle"),
            typed.tx_put(ArtifactsUnique(PK=f"UNIQUE#bundle_request#{req.artifact_request_id}", SK="UNIQUE", bundle_id=bid), ddb.NOT_EXISTS,
                         _Raced("a bundle exists for this request", op="request sentinel"), "one bundle per request"),
            typed.tx_put(ArtifactsUnique(PK=f"UNIQUE#bundle_root_version#{root}#{version}", SK="UNIQUE", bundle_id=bid), ddb.NOT_EXISTS,
                         ArtifactError("LINEAGE_VERSION_TAKEN", "another bundle already has this lineage version", 409), "root version"),
        ]
        if parent is not None:
            ops.append(ddb.Update(CTX, parent.PK, parent.SK, "ADD #cc :one", names={"#cc": "child_count", "#sub": "subject", "#st": "status"},
                                  values={":one": 1, ":sub": plan.subject, ":ret": "RETIRED"},
                                  cond=ddb.Cond("#sub = :sub AND #st <> :ret"),
                                  conflict=ArtifactError("INVALID_LINEAGE", "parent bundle subject must match and not be retired"),
                                  label="parent"))
        ops.append(typed.tx_put(ArtifactsValidation(
            PK=f"BUNDLE#{bid}", SK=f"VALIDATION#{created}#{vid}", artifact_bundle_id=bid, created_at=now, report=output["validation"],
            valid=bool(output["validation"]["valid"]), validation_result_id=vid, validator_version=runtime.VERSION,
            actor=_actor_name(actor)), ddb.NOT_EXISTS, label="validation"))
        ops.append(_audit(actor, "GENERATE", str(bid), after={"artifact_request_id": str(req.artifact_request_id), "status": status,
                                                              "version": version}))
        return ops

    def _sync_tags(self, bundle: ArtifactsBundle) -> None:
        """BUNDLETAG projection: one item per tag, its GSI2 sort key carrying the bundle's status (re-run on every status change)."""
        created = _enc(bundle.created_at)
        for kind, tags in (("concept", bundle.tags.concept), ("skill", bundle.tags.skill), ("theorem", bundle.tags.theorem)):
            for tag in tags:
                typed.put(ArtifactsBundletag(
                    PK=f"BUNDLE#{bundle.artifact_bundle_id}", SK=f"TAG#{kind}#{tag}", GSI2PK=f"TAG#{kind}#{tag}",
                    GSI2SK=f"{bundle.status}#{created}#{bundle.artifact_bundle_id}", artifact_bundle_id=bundle.artifact_bundle_id,
                    asset_types=list(bundle.asset_types), difficulty_band=bundle.difficulty_band, status=bundle.status,
                    subject=bundle.subject, tag=tag, tag_type=kind))

    # ------------------------------------------------------------------ lifecycle

    def _guarded_status_change(self, bundle: ArtifactsBundle, new_status: str, allowed: tuple[str, ...], actor: dict, action: str,
                               extra_set: str = "", extra_names: dict | None = None, extra_values: dict | None = None) -> ArtifactsBundle:
        if bundle.status not in allowed:
            raise ArtifactError("INVALID_BUNDLE_STATE", f"{action.lower()} needs a bundle in {' or '.join(allowed)}, not {bundle.status}", 409)
        names = {"#st": "status", "#g1": "GSI1PK", "#ver": "version", "#upd": "updated_at", **(extra_names or {})}
        values = {":new": new_status, ":g1": f"BUNDLE#{new_status}#{bundle.subject}", ":one": 1, ":v": bundle.version, ":now": ddb.now_iso(),
                  **{f":a{i}": s for i, s in enumerate(allowed)}, **(extra_values or {})}
        guard = "#ver = :v AND #st IN (" + ", ".join(f":a{i}" for i in range(len(allowed))) + ")"
        try:
            ddb.transact([
                ddb.Update(CTX, bundle.PK, bundle.SK, "SET #st = :new, #g1 = :g1, #ver = #ver + :one, #upd = :now" + extra_set,
                           names=names, values=values, cond=ddb.Cond(guard), conflict=_Raced("bundle changed", op="bundle"), label="bundle"),
                _audit(actor, action, str(bundle.artifact_bundle_id), before={"status": bundle.status}, after={"status": new_status})])
        except _Raced:
            raise ArtifactError("BUNDLE_CHANGED", "bundle changed concurrently; read it again and retry", 409) from None
        fresh = typed.require(ArtifactsBundle, bundle.PK, bundle.SK)
        self._sync_tags(fresh)
        return fresh

    def _move_vector(self, bundle: ArtifactsBundle, status: str) -> None:
        """Keep the search index in step with the bundle: a published bundle's vector is public, a draft owned by a learner is private,
        a retired one stays (so it can be reactivated) but is filtered out by its status."""
        if bundle.embedding is None:
            return
        owner = None if bundle.owner_student_id is None else str(bundle.owner_student_id)
        stored = artifact_vectors.get_vector(str(bundle.artifact_bundle_id), viewer_student_id=owner)
        if stored is None:
            return
        if status == "RETIRED":
            artifact_vectors.set_status(str(bundle.artifact_bundle_id), "RETIRED")
            return
        artifact_vectors.index_bundle(
            str(bundle.artifact_bundle_id), stored.search_text_sha256 or bundle.search_text_sha256, stored.vector, subject=bundle.subject,
            status=status, concept_tags=bundle.tags.concept, skill_tags=bundle.tags.skill, theorem_tags=bundle.tags.theorem,
            owner_student_id=owner if status == "DRAFT" else None)

    def publish_bundle(self, bundle_id: Any, actor: dict) -> dict:
        _admin_only(actor, "publish reusable bundles")
        current = self._bundle(bundle_id, actor)
        if current.status == "RETIRED":
            raise ArtifactError("BUNDLE_RETIRED", "reactivate a retired bundle instead of publishing it", 409)
        report = self.validate_bundle(bundle_id, actor)
        if not report["valid"]:
            raise ArtifactError("VALIDATION_FAILED", "; ".join(report["errors"]))
        now = ddb.now_iso()
        fresh = self._guarded_status_change(
            current, "PUBLISHED", ("DRAFT", "PUBLISHED"), actor, "PUBLISH", ", #pa = if_not_exists(#pa, :now), #pb = :by",
            {"#pa": "published_at", "#pb": "published_by"}, {":by": _actor_name(actor), ":now": now})
        self._move_vector(fresh, "PUBLISHED")
        return _bundle_dict(fresh)

    def retire_bundle(self, bundle_id: Any, reason: str, actor: dict) -> dict:
        _admin_only(actor, "retire bundles")
        current = self._bundle(bundle_id, actor)
        fresh = self._guarded_status_change(
            current, "RETIRED", ("PUBLISHED",), actor, "RETIRE", ", #ra = :now, #rb = :by, #rr = :why",
            {"#ra": "retired_at", "#rb": "retired_by", "#rr": "retired_reason"}, {":by": _actor_name(actor), ":why": reason, ":now": ddb.now_iso()})
        self._move_vector(fresh, "RETIRED")
        return _bundle_dict(fresh)

    def reactivate_bundle(self, bundle_id: Any, actor: dict) -> dict:
        _admin_only(actor, "reactivate bundles")
        current = self._bundle(bundle_id, actor)
        fresh = self._guarded_status_change(current, "PUBLISHED", ("RETIRED",), actor, "REACTIVATE")
        self._move_vector(fresh, "PUBLISHED")
        return _bundle_dict(fresh)

    def delete_bundle(self, bundle_id: Any, actor: dict) -> dict:
        _admin_only(actor, "delete draft bundles")
        b = self._bundle(bundle_id, actor)
        if b.status != "DRAFT" or b.child_count:
            raise ArtifactError("BUNDLE_NOT_DELETABLE", "only a draft without derived bundles can be deleted", 409)
        req = self._find_request(b.artifact_request_id)
        for a in b.resolve("assets") or []:
            object_store.delete_object(a.object_key)
        ops: list[ddb.TxOp] = [
            ddb.Delete(CTX, b.PK, b.SK, ddb.Cond("#ver = :v AND #st = :d AND #cc = :z", {"#ver": "version", "#st": "status", "#cc": "child_count"},
                                                {":v": b.version, ":d": "DRAFT", ":z": 0}), _Raced("bundle changed", op="bundle"), "bundle"),
            ddb.Delete(CTX, f"UNIQUE#bundle_request#{b.artifact_request_id}", "UNIQUE"),
            ddb.Delete(CTX, f"UNIQUE#bundle_root_version#{b.root_bundle_id}#{b.bundle_version}", "UNIQUE")]
        if req is not None:
            ops.append(ddb.Update(CTX, req.PK, req.SK, "SET #st = :req, #g2 = :g2, #ver = #ver + :one, #upd = :now REMOVE #bid",
                                  names={"#st": "status", "#g2": "GSI2PK", "#ver": "version", "#upd": "updated_at", "#bid": "bundle_id"},
                                  values={":req": "REQUESTED", ":g2": "ARTREQ#STATUS#REQUESTED", ":one": 1, ":now": ddb.now_iso()}, label="request"))
        if b.parent_bundle_id is not None:
            ops.append(ddb.Update(CTX, f"BUNDLE#{b.parent_bundle_id}", "META", "ADD #cc :m", names={"#cc": "child_count"}, values={":m": -1},
                                  cond=ddb.EXISTS, label="parent"))
        ops.append(_audit(actor, "DELETE_DRAFT", str(bundle_id), before={"status": "DRAFT"}))
        ddb.transact(ops)
        rest = typed.query(CTX, b.PK, limit=200).items
        children = [(i.PK, i.SK) for i in rest]
        for i in range(0, len(children), CHUNK):
            ddb.transact([ddb.Delete(CTX, pk, sk) for pk, sk in children[i:i + CHUNK]])
        if b.embedding is not None:
            artifact_vectors.remove_bundle(str(bundle_id))
        return {"deleted": True, "artifact_bundle_id": str(bundle_id)}

    # ------------------------------------------------------------------ staff reads

    def get_bundle_detail(self, bundle_id: Any, actor: dict) -> dict:
        _admin_only(actor, "read bundle details")
        b = self._bundle(bundle_id, actor)
        history = typed.query(ArtifactsValidation, b.PK, sk_begins="VALIDATION#", forward=False, limit=50).items
        return {**_bundle_dict(b), "owner_student_id": None if b.owner_student_id is None else str(b.owner_student_id),
                "root_bundle_id": str(b.root_bundle_id), "child_count": b.child_count, "tags": b.tags.model_dump(),
                "assets": [_asset_dict(a, bundle_id) for a in b.resolve("assets") or []],
                "embedding": None if b.embedding is None else b.embedding.model_dump(mode="json"),
                "retired_at": None if b.retired_at is None else _enc(b.retired_at), "retired_reason": b.retired_reason,
                "validation_history": [{"validation_result_id": str(v.validation_result_id), "valid": v.valid, "validator_version": v.validator_version,
                                        "created_at": _enc(v.created_at), "actor": v.actor, "report": v.resolve("report")} for v in history]}

    def _browse(self, actor: dict, *, status: str | None, subject: str | None, body: Any = None) -> list[ArtifactsBundle]:
        """Bundles newest first from the GSI1 partitions ``BUNDLE#<status>#<subject>``; tag filters read the BUNDLETAG GSI2 partitions."""
        statuses = ("PUBLISHED",) if actor["role"] != "ADMIN" else ((status,) if status else BUNDLE_STATUSES)
        if actor["role"] != "ADMIN" and status not in (None, "PUBLISHED"):
            return []
        subjects = (subject,) if subject else SUBJECTS
        tag = next(((k, v) for k, v in (("concept", getattr(body, "concept_id", None)), ("skill", getattr(body, "skill_id", None)),
                                        ("theorem", getattr(body, "theorem_id", None))) if v), None)
        found: dict[str, ArtifactsBundle] = {}
        if tag:
            ids: list[tuple[str, str]] = []
            for st in statuses:
                token = None
                while len(ids) < BROWSE_CAP:
                    page = typed.query(ArtifactTagRow, f"TAG#{tag[0]}#{tag[1]}", index="GSI2", sk_begins=f"{st}#", forward=False, limit=200,
                                       next_token=token)
                    ids += [(t.PK, "META") for t in page.items]
                    token = page.next_token
                    if token is None:
                        break
            for b in typed.batch_get(ArtifactsBundle, ids):
                found[str(b.artifact_bundle_id)] = b
        else:
            for st in statuses:
                for sj in subjects:
                    token, read = None, 0
                    while read < BROWSE_CAP:
                        page = typed.query(ArtifactsBundle, f"BUNDLE#{st}#{sj}", index="GSI1", forward=False, limit=200, next_token=token)
                        for b in page.items:
                            found[str(b.artifact_bundle_id)] = b
                        read += len(page.items)
                        token = page.next_token
                        if token is None:
                            break
        rows = [b for b in found.values() if b.status in statuses and (not subject or b.subject == subject)]
        if body is not None:
            rows = [b for b in rows if (not body.difficulty_band or b.difficulty_band == body.difficulty_band)
                    and (not body.asset_type or body.asset_type in b.asset_types)]
        rows.sort(key=lambda b: (b.created_at, str(b.artifact_bundle_id)), reverse=True)
        return rows

    def list_bundles(self, actor: dict, *, status: str | None, subject: str | None, limit: int, offset: int, q: str | None = None) -> dict:
        _admin_only(actor, "browse every bundle")
        rows = self._browse(actor, status=status, subject=subject)
        if q:
            needle = q.strip().lower()
            rows = [b for b in rows if needle in " ".join([b.title, b.topic, b.subtopic or "", b.summary]).lower()]
        return {"items": [_bundle_dict(b) | {"owner_student_id": None if b.owner_student_id is None else str(b.owner_student_id)}
                          for b in rows[offset:offset + limit]], "has_more": len(rows) > offset + limit}

    # ------------------------------------------------------------------ search and vectors

    def _hydrate(self, ids: list[str]) -> dict[str, dict]:
        out = {}
        for b in typed.batch_get(ArtifactsBundle, [(f"BUNDLE#{i}", "META") for i in ids]):
            out[str(b.artifact_bundle_id)] = {
                "artifact_bundle_id": str(b.artifact_bundle_id), "subject": b.subject, "topic": b.topic, "title": b.title,
                "summary": b.summary, "status": b.status, "metadata": b.resolve("metadata"), "difficulty_band": b.difficulty_band,
                "asset_types": list(b.asset_types), "search_text_sha256": b.search_text_sha256}
        return out

    def search_bundles(self, body: Any, actor: dict, semantic: bool = False) -> dict:
        if semantic:
            return runtime._semantic_s3(None, body, actor, hydrate=self._hydrate)
        rows = self._browse(actor, status=None, subject=body.subject, body=body)
        wanted = _tokens(body.query)
        scored = []
        for b in rows:
            if not wanted:
                scored.append((0.0, b))
                continue
            haystack = _tokens(" ".join([b.title, b.summary, b.topic, b.subtopic or "", *b.tags.concept, *b.tags.skill, *b.tags.theorem]))
            hits = len(wanted & haystack)
            if hits:
                scored.append((hits / len(wanted), b))
        if wanted:
            scored.sort(key=lambda x: (-x[0], str(x[1].artifact_bundle_id)))
        page = scored[body.offset:body.offset + body.limit]
        return {"mode": "LEXICAL", "status": "AVAILABLE",
                "results": [{"artifact_bundle_id": str(b.artifact_bundle_id), "subject": b.subject, "topic": b.topic, "title": b.title,
                             "summary": b.summary, "status": b.status, "metadata": b.resolve("metadata"), "score": score}
                            for score, b in page],
                "total": len(scored), "limit": body.limit, "offset": body.offset}

    def find_similar(self, bundle_id: Any, body: Any, actor: dict) -> dict:
        b = self._bundle(bundle_id, actor)
        try:
            profile = runtime.embedding_profile()
        except ArtifactError as exc:
            return {"mode": "SEMANTIC", "status": "UNAVAILABLE", "reason": exc.code, "results": []}
        stored = artifact_vectors.get_vector(str(bundle_id), viewer_student_id=actor.get("student_id"))
        if stored is None or stored.search_text_sha256 != b.search_text_sha256:
            return {"mode": "SEMANTIC", "status": "UNAVAILABLE", "reason": "SOURCE_NOT_INDEXED", "results": []}
        return runtime._semantic_s3(None, body.model_copy(update={
            "query_embedding": None, "generate_embedding": False, "model": profile["model"], "dimensions": profile["dimensions"]}),
            actor, vector=stored.vector, exclude=str(bundle_id), hydrate=self._hydrate)

    def index_bundle(self, bundle_id: Any, body: Any, actor: dict) -> dict:
        _admin_only(actor, "index reusable bundles")
        b = self._bundle(bundle_id, actor)
        if b.search_text_sha256 != body.search_text_sha256:
            raise ArtifactError("STALE_SEARCH_TEXT", "embedding source hash does not match bundle search text", 409)
        profile = runtime.embedding_profile()
        if body.model != profile["model"] or body.dimensions != profile["dimensions"]:
            raise ArtifactError("EMBEDDING_PROFILE_MISMATCH", "requested model/dimensions differ from configured profile")
        runtime._require_vector_dimensions(profile)
        embedding = body.embedding if body.embedding is not None else runtime._embed(b.resolve("search_text"), profile)
        owner = None if b.owner_student_id is None or b.status != "DRAFT" else str(b.owner_student_id)
        artifact_vectors.index_bundle(
            str(bundle_id), body.search_text_sha256, embedding, subject=b.subject, status=b.status, concept_tags=b.tags.concept,
            skill_tags=b.tags.skill, theorem_tags=b.tags.theorem, owner_student_id=owner)
        family = Family.ARTIFACT_PRIVATE if owner else Family.ARTIFACT_PUBLIC
        coordinates = {"dimensions": profile["dimensions"], "index_name": family.index_name, "indexed_at": ddb.now_iso(),
                       "model": body.model, "search_text_sha256": body.search_text_sha256}
        ddb.transact([
            ddb.Update(CTX, b.PK, b.SK, "SET #e = :e, #ver = #ver + :one, #upd = :now",
                       names={"#e": "embedding", "#ver": "version", "#upd": "updated_at", "#h": "search_text_sha256"},
                       values={":e": coordinates, ":one": 1, ":now": ddb.now_iso(), ":h": body.search_text_sha256},
                       cond=ddb.Cond("#h = :h"), conflict=ArtifactError("STALE_SEARCH_TEXT", "bundle search text changed while indexing", 409),
                       label="bundle"),
            _audit(actor, "INDEX", str(bundle_id), after={"model": body.model, "dimensions": profile["dimensions"],
                                                          "search_text_sha256": body.search_text_sha256})])
        return {"artifact_bundle_id": str(bundle_id), "status": "INDEXED", "model": body.model, "dimensions": profile["dimensions"],
                "provider": profile["provider"], "embedding_source": "PROVIDER_EXPLICIT" if body.generate_embedding else "SUPPLIED_VECTOR"}

    def reindex_bundles(self, body: Any, actor: dict) -> dict:
        _admin_only(actor, "reindex reusable bundles")
        raise ArtifactError("REINDEX_NOT_NEEDED_ON_DYNAMODB",
                            "vectors are written by /bundles/{id}/index straight into S3 Vectors; there is no pgvector copy to migrate", 409)
