"""``geometry`` store on DynamoDB (``mb-geometry``), requirement 70 C4 and requirement 71 WP8.

Everything of one owner lives in that owner's partition ``<ownerPK>`` (``STUDENT#<uuid>`` for a learner, ``STAFF#<principal>`` for
staff), so the owner check is the key condition: a scene id that belongs to somebody else is simply not found, and a learner can
choose any scene id without learning anything about other owners (GEO-F03).

* ``SCENE#<sid>``                head; ``current_version`` moves only with the version it points at (CAS); GSI1 lists the owner's scenes
* ``SCENE#<sid>#V#<pad8 v>``     immutable version (descriptors of the frame JSON and the SVG, which stay in the private object store)
* ``RECEIPT#<key>``              idempotency receipt, written in the same transaction as the version (``ttl`` 30 days)
* ``RUN#<id>`` / ``...#REVIEW#<pad8 n>``  interpretation evidence (``ttl`` 180 days), latest review on the run, history as items;
                                 GSI1 lists an owner's runs, GSI2 ``RUNS#<NONE|ACCEPTED|...>`` is the staff triage queue
* ``AUDIT#GEOMETRY#<yyyymm>``    review audit, same transaction as the review

Nothing is ever deleted here; no condition reads or writes evidence attributes after creation except the review update. Object
writes happen before the transaction and are removed again when it does not commit.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import time
import uuid
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from geometry_scene.errors import GeometryError, InvalidFrame, VersionConflict
from geometry_scene.repository import ReplayConflict, SceneNotFound
from geometry_scene.schemas import Frame, SceneInput, StateDelta
from geometry_scene.service import apply_delta, create_scene, validate_frame

from mathbank_rest import object_store
from mathbank_rest.models.manual.geometry_runtime import (
    GeometryAudit,
    GeometryReceipt,
    GeometryRun,
    GeometryRunreview,
    GeometryScene,
    GeometryScenever,
)
from mathbank_rest.models.manual.wp8_projections import GeometryRunRow, GeometrySceneRow
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.errors import ConditionFailed
from mathbank_rest.stores.geometry.errors import GeometryStorageError

LOG = logging.getLogger("mathbank_rest.stores.geometry")

CTX = "geometry"
RECEIPT_TTL_DAYS = 30
RUN_TTL_DAYS = 180
REVIEW_STATES = ("NONE", "ACCEPTED", "REJECTED", "NEEDS_REVISION")


class _ReceiptRace(ConditionFailed):
    """Another request with the same idempotency key committed first."""


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def _bucket() -> str:
    try:
        return object_store._config()["MATHBANK_OBJECT_BUCKET"] or "mathbank-runtime"
    except Exception:  # noqa: BLE001
        return "mathbank-runtime"


def owner_key(owner: str) -> tuple[str, dict]:
    """``'admin'`` / any staff principal -> ``STAFF#<principal>``; a canonical lowercase UUID -> ``STUDENT#<uuid>``."""
    try:
        u = str(uuid.UUID(owner))
    except (ValueError, AttributeError, TypeError):
        u = None
    if u is not None and u == str(owner).lower():
        return f"STUDENT#{u}", {"student_id": uuid.UUID(u)}
    return f"STAFF#{owner}", {"staff_principal": str(owner)}


def _pad(n: int) -> str:
    return str(int(n)).zfill(8)


def _storage_boundary(fn):
    from functools import wraps

    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ClientError, BotoCoreError, OSError) as exc:
            raise GeometryStorageError("private geometry storage unavailable") from exc

    return wrapped


class DynamoDBGeometryStore:
    backend = "dynamodb"

    def __init__(self, objects=object_store):
        self.objects = objects

    # ------------------------------------------------------------------ objects

    def _asset(self, value: bytes, suffix: str, uploaded: list[str]) -> dict:
        if not 0 < len(value) <= object_store.MAX_OBJECT_BYTES:
            raise GeometryError("geometry asset exceeds the private object size limit")
        asset = self.objects.put_bytes(value, suffix)
        uploaded.append(asset["object_key"])
        return {**asset, "bucket": _bucket()}

    def _bytes(self, asset) -> bytes:
        data = self.objects.read_bytes(asset.object_key)
        if len(data) != asset.size_bytes or hashlib.sha256(data).hexdigest() != asset.sha256:
            raise GeometryStorageError("geometry asset integrity check failed")
        return data

    def _discard(self, uploaded: list[str]) -> None:
        failures = []
        for key in uploaded:
            try:
                self.objects.delete_object(key)
            except (OSError, ValueError) as exc:
                failures.append(exc)
        if failures:
            raise GeometryStorageError("geometry rollback object cleanup failed") from failures[0]

    # ------------------------------------------------------------------ reads

    def _head(self, scene_id: str, owner: str) -> GeometryScene:
        pk, _ = owner_key(owner)
        head = typed.get(GeometryScene, pk, f"SCENE#{scene_id}")
        if head is None:
            raise SceneNotFound("scene not found")
        return head

    def _read(self, scene_id: str, version: int, owner: str) -> Frame:
        pk, _ = owner_key(owner)
        item = typed.get(GeometryScenever, pk, f"SCENE#{scene_id}#V#{_pad(version)}")
        assets = None if item is None else item.resolve("assets")
        if item is None or assets is None:
            raise SceneNotFound("scene/version not found")
        try:
            payload = json.loads(self._bytes(assets.frame))
            payload["svg"] = self._bytes(assets.svg).decode()
            frame = Frame.model_validate(payload)
            if frame.version != version or frame.scene_state.scene_id != scene_id:
                raise ValueError("frame identity mismatch")
            if not validate_frame(frame).valid:
                raise ValueError("stored frame is invalid")
            return frame
        except (ValueError, KeyError, TypeError) as exc:
            raise GeometryStorageError("stored geometry frame is corrupt") from exc

    def _replay(self, owner: str, key: str | None, digest: str) -> Frame | None:
        if key is None:
            return None
        if not isinstance(key, str) or not 1 <= len(key) <= 200:
            raise GeometryError("idempotency key must contain 1 to 200 characters")
        pk, _ = owner_key(owner)
        receipt = typed.get(GeometryReceipt, pk, f"RECEIPT#{key}")
        if receipt is None or (receipt.ttl is not None and receipt.ttl <= time.time()):     # TTL deletion is asynchronous
            return None
        if receipt.request_hash != digest:
            raise ReplayConflict("idempotency key already used for another request")
        return self._read(receipt.scene_id, receipt.version or 0, owner)

    @_storage_boundary
    def read(self, scene_id, version, owner):
        return self._read(scene_id, version, owner)

    @_storage_boundary
    def current(self, scene_id, owner):
        return self._read(scene_id, self._head(scene_id, owner).current_version, owner)

    @_storage_boundary
    def frames(self, scene_id, owner):
        self._head(scene_id, owner)
        pk, _ = owner_key(owner)
        versions, token = [], None
        while True:
            page = typed.query(GeometryScenever, pk, sk_begins=f"SCENE#{scene_id}#V#", limit=200, next_token=token)
            versions += [int(i.SK.rsplit("#", 1)[1]) for i in page.items]
            token = page.next_token
            if token is None:
                break
        return [{"version": v, "render_path": f"/v1/geometry-scenes/{scene_id}/versions/{v}/render"} for v in sorted(versions)]

    @_storage_boundary
    def lookup_receipt(self, owner, key, operation, body):
        """Preflight receipt lookup with the same canonical hash as acceptance (``operation='interpret'`` + the request dict)."""
        return self._replay(owner, key, _digest([operation, body]))

    @_storage_boundary
    def list_scenes(self, owner, limit=50):
        if not 1 <= limit <= 100:
            raise GeometryError("scene list limit must be between 1 and 100")
        pk, _ = owner_key(owner)
        page = typed.query(GeometrySceneRow, f"{pk}#SCENES", index="GSI1", forward=False, limit=limit)
        return [{"scene_id": r.scene_id, "current_version": r.current_version, "created_at": ddb.encode(r.created_at)} for r in page.items]

    # ------------------------------------------------------------------ acceptance

    def _publish_ops(self, frame: Frame, owner: str, expected_version: int | None, key: str | None, digest: str, lineage: dict | None,
                     uploaded: list[str]) -> tuple[Frame, list[ddb.TxOp]]:
        frame = Frame.model_validate(frame.model_dump(mode="json"))
        report = validate_frame(frame)
        if not report.valid:
            raise InvalidFrame("; ".join(report.errors), frame)
        frame = frame.model_copy(update={"validation": report})                 # never trust a caller-provided PASS report
        scene_id = frame.scene_state.scene_id
        pk, who = owner_key(owner)
        now = dt.datetime.now(dt.UTC)
        if expected_version is None:
            if frame.version != 0 or frame.applied_delta is not None:
                raise VersionConflict("initial candidate must have version zero and no delta")
            head_op = typed.tx_put(
                GeometryScene(PK=pk, SK=f"SCENE#{scene_id}", version=1, GSI1PK=f"{pk}#SCENES", GSI1SK=f"{ddb.encode(now)}#{scene_id}",
                              created_at=now, updated_at=now, current_version=0, owner=owner, scene_id=scene_id, **who),
                ddb.NOT_EXISTS, VersionConflict("scene identity already exists"), "scene")
        else:
            current = self._head(scene_id, owner).current_version
            if current != expected_version or frame.version != expected_version + 1:
                raise VersionConflict(f"expected version {expected_version}; current {current}")
            previous = self._read(scene_id, current, owner)
            if frame.applied_delta is None or apply_delta(previous, frame.applied_delta) != frame:
                raise GeometryError("candidate must replay cumulatively from the accepted frame")
            head_op = ddb.Update(
                CTX, pk, f"SCENE#{scene_id}", "SET #cv = :n, #ver = #ver + :one, #upd = :now",
                names={"#cv": "current_version", "#ver": "version", "#upd": "updated_at"},
                values={":n": frame.version, ":one": 1, ":now": ddb.encode(now), ":exp": expected_version},
                cond=ddb.Cond("#cv = :exp"), conflict=VersionConflict("accepted scene changed concurrently"), label="scene head")
        lineage = lineage or {}
        if len(_json(lineage)) > 65536:
            raise GeometryError("lineage exceeds 64 KiB")
        assets = {"frame": self._asset(_json(frame.model_dump(mode="json", exclude={"svg"})), "json", uploaded),
                  "svg": self._asset(frame.svg.encode(), "svg", uploaded)}
        ops = [head_op, typed.tx_put(
            GeometryScenever(PK=pk, SK=f"SCENE#{scene_id}#V#{_pad(frame.version)}", version=frame.version, assets=assets, created_at=now,
                             lineage=lineage, scene_id=scene_id),
            ddb.NOT_EXISTS, VersionConflict("scene version already exists"), "scene version")]
        if key is not None:
            ops.append(typed.tx_put(
                GeometryReceipt(PK=pk, SK=f"RECEIPT#{key}", version=frame.version, created_at=now, key=key, request_hash=digest,
                                scene_id=scene_id, version_created_at=now, ttl=ddb.epoch_after(RECEIPT_TTL_DAYS)),
                ddb.NOT_EXISTS, _ReceiptRace("receipt exists", op="receipt"), "receipt"))
        return frame, ops

    def _write(self, owner: str, key: str | None, digest: str, build, expected_version: int | None, lineage: dict | None = None):
        uploaded: list[str] = []
        try:
            replay = self._replay(owner, key, digest)
            if replay is not None:
                return replay, True
            frame, ops = self._publish_ops(build(), owner, expected_version, key, digest, lineage, uploaded)
            try:
                ddb.transact(ops)
            except (_ReceiptRace, VersionConflict) as exc:
                # a request with the same key may have won the race: its committed receipt is the answer
                self._discard(uploaded)
                uploaded = []
                winner = self._replay(owner, key, digest)
                if winner is not None:
                    return winner, True
                if isinstance(exc, _ReceiptRace):
                    raise VersionConflict("a concurrent request with this idempotency key is still committing") from None
                raise
            return frame, False
        except InvalidFrame as exc:
            self._discard(uploaded)
            self.save_run(owner, "failed_" + uuid4().hex, {"status": "FAILED_CANDIDATE", "request_hash": digest,
                                                           "frame": exc.frame.model_dump(mode="json")})
            raise
        except Exception:
            self._discard(uploaded)                     # UUID write-once objects belong exclusively to this uncommitted transaction
            raise

    @_storage_boundary
    def create(self, request: SceneInput, owner, key=None):
        digest = _digest(["create", request.model_dump(mode="json")])
        if request.scene_id is None:
            request = request.model_copy(update={"scene_id": "scene_" + uuid4().hex})
        return self._write(owner, key, digest, lambda: create_scene(request), None)

    @_storage_boundary
    def apply(self, scene_id, delta: StateDelta, owner, key=None):
        digest = _digest(["apply:" + scene_id, delta.model_dump(mode="json")])

        def build():
            current = self._head(scene_id, owner).current_version
            if current != delta.expected_version:
                raise VersionConflict(f"expected version {delta.expected_version}; current {current}")
            return apply_delta(self._read(scene_id, current, owner), delta)

        return self._write(owner, key, digest, build, delta.expected_version)

    @_storage_boundary
    def commit_candidate(self, frame: Frame, owner, expected_version, key, lineage=None, *, request_body=None):
        digest = (_digest(["interpret", request_body]) if request_body is not None
                  else _digest(["candidate", frame.model_dump(mode="json"), expected_version, lineage]))
        return self._write(owner, key, digest, lambda: frame, expected_version, lineage)

    # ------------------------------------------------------------------ runs

    @_storage_boundary
    def save_run(self, owner, run_id, evidence):
        if not isinstance(run_id, str) or not 1 <= len(run_id) <= 200 or "#" in run_id:
            raise GeometryError("run ID must contain 1 to 200 characters and no '#'")
        data = _json(evidence)
        digest = hashlib.sha256(data).hexdigest()
        pk, _ = owner_key(owner)
        existing = typed.get(GeometryRun, pk, f"RUN#{run_id}")
        if existing is None:
            uploaded: list[str] = []
            try:
                asset = self._asset(data, "json", uploaded)
                now = dt.datetime.now(dt.UTC)
                created = ddb.encode(now)
                item = GeometryRun(
                    PK=pk, SK=f"RUN#{run_id}", version=1, GSI1PK=f"{pk}#RUNS", GSI1SK=f"{created}#{run_id}", GSI2PK="RUNS#NONE",
                    GSI2SK=f"{created}#{owner}#{run_id}", created_at=now, evidence_asset=asset, evidence_hash=digest, owner=owner,
                    run_id=run_id, review_count=0, ttl=ddb.epoch_after(RUN_TTL_DAYS),
                    status="FAILED_CANDIDATE" if run_id.startswith("failed_") else None)
                typed.put_new(item)
            except ConditionFailed:
                self._discard(uploaded)
                existing = typed.require(GeometryRun, pk, f"RUN#{run_id}")
            except Exception:
                self._discard(uploaded)
                raise
        if existing is not None and existing.evidence_hash != digest:
            raise ReplayConflict("run ID already has different evidence")
        return {"run_id": run_id}

    @_storage_boundary
    def read_run(self, owner, run_id):
        pk, _ = owner_key(owner)
        run = typed.get(GeometryRun, pk, f"RUN#{run_id}")
        if run is None:
            raise SceneNotFound("geometry run not found")
        try:
            return json.loads(self._bytes(run.evidence_asset))
        except (ValueError, KeyError, TypeError) as exc:
            raise GeometryStorageError("stored geometry evidence is corrupt") from exc

    @_storage_boundary
    def list_runs(self, owner, limit=50):
        if not 1 <= limit <= 100:
            raise GeometryError("run list limit must be between 1 and 100")
        pk, _ = owner_key(owner)
        page = typed.query(GeometryRunRow, f"{pk}#RUNS", index="GSI1", forward=False, limit=limit)
        return [{"run_id": r.run_id, "created_at": ddb.encode(r.created_at), "review": r.review} for r in page.items]

    @_storage_boundary
    def list_runs_by_review(self, review_state="NONE", limit=50):
        """GEO-E03: runs of every owner in one review state (``NONE`` = not reviewed yet), newest first."""
        if review_state not in REVIEW_STATES:
            raise GeometryError(f"review state must be one of {', '.join(REVIEW_STATES)}")
        if not 1 <= limit <= 100:
            raise GeometryError("run list limit must be between 1 and 100")
        page = typed.query(GeometryRunRow, f"RUNS#{review_state}", index="GSI2", forward=False, limit=limit)
        return [{"run_id": r.run_id, "owner": r.owner, "created_at": ddb.encode(r.created_at), "review": r.review} for r in page.items]

    @_storage_boundary
    def review_run(self, owner, run_id, review, reviewed_by=None):
        pk, _ = owner_key(owner)
        run = typed.get(GeometryRun, pk, f"RUN#{run_id}")
        if run is None:
            raise SceneNotFound("geometry run not found")
        decision = review.get("decision") if isinstance(review, dict) else None
        if decision not in REVIEW_STATES[1:]:
            raise GeometryError("review decision must be ACCEPTED, REJECTED or NEEDS_REVISION")
        now = ddb.now_iso()
        actor = reviewed_by or "admin"
        number = run.review_count + 1
        history = GeometryRunreview(PK=pk, SK=f"RUN#{run_id}#REVIEW#{_pad(number)}", run_id=run_id, decision=decision,
                                    note=review.get("note"), review=review, reviewed_by=actor, reviewed_at=now, ttl=run.ttl)
        audit_now = ddb.now_iso()
        audit = GeometryAudit(PK=f"AUDIT#GEOMETRY#{audit_now[:4]}{audit_now[5:7]}", SK=f"{audit_now}#{uuid4()}", action="REVIEW_RUN",
                              actor=actor, target=f"{owner}/{run_id}", after_sha256=_digest(review))
        ddb.transact([
            ddb.Update(CTX, pk, run.SK,
                       "SET #r = :r, #by = :by, #at = :now, #rc = #rc + :one, #g2 = :g2, #ver = if_not_exists(#ver, :zero) + :one, #upd = :now",
                       names={"#r": "review", "#by": "reviewed_by", "#at": "reviewed_at", "#rc": "review_count", "#g2": "GSI2PK",
                              "#ver": "version", "#upd": "updated_at"},
                       values={":r": review, ":by": actor, ":now": now, ":one": 1, ":zero": 0, ":g2": f"RUNS#{decision}",
                               ":n": run.review_count},
                       cond=ddb.Cond("attribute_exists(PK) AND #rc = :n"),
                       conflict=VersionConflict("run was reviewed concurrently; read it again"), label="run"),
            typed.tx_put(history, ddb.NOT_EXISTS, VersionConflict("review already recorded"), "review"),
            typed.tx_put(audit, ddb.NOT_EXISTS, label="audit")])
        return {"run_id": run_id, "review": review}
