"""Artifacts on PostgreSQL: today's SQL (``mathbank_rest.artifact_runtime``), one transaction per call, behaviour unchanged.
The lifecycle additions of requirement 70 C4 (retire, reject, delete, staff queues) exist only on DynamoDB and answer 501 here."""
from __future__ import annotations

from sqlalchemy import text

from mathbank_rest import artifact_runtime as runtime
from mathbank_rest import object_store
from mathbank_rest.db.postgres import engine


def _run(fn, *args, object_keys: list[str] | None = None, **kwargs):
    try:
        with engine.begin() as conn:
            return fn(conn, *args, **kwargs)
    except Exception:
        # SQL rollback cannot roll back an object write. Remove only this command's objects.
        for key in object_keys or []:
            try:
                object_store.delete_object(key)
            except OSError:
                pass
        raise


def _only_on_dynamodb(what: str):
    raise runtime.ArtifactError("NOT_AVAILABLE_ON_POSTGRES", f"{what} needs ARTIFACTS_STORE=dynamodb", 501)


class PostgresArtifactsStore:
    backend = "postgres"

    def create_request(self, plan, actor):
        return _run(runtime.create_request, plan, actor)

    def get_request(self, request_id, actor):
        return _run(runtime.get_request, request_id, actor)

    def list_requests(self, actor, limit, offset):
        def op(conn):
            rows = conn.execute(
                text("SELECT * FROM artifact_runtime.artifact_request WHERE owner_student_id = CAST(:owner AS uuid) "
                     "ORDER BY created_at DESC, artifact_request_id LIMIT :n OFFSET :o"),
                {"owner": actor["student_id"], "n": limit + 1, "o": offset}).mappings().all()
            return {"items": [dict(r) for r in rows[:limit]], "has_more": len(rows) > limit}

        if actor["role"] == "ADMIN":
            _only_on_dynamodb("the staff request queue")
        return _run(op)

    def list_admin_requests(self, actor, *, status, subject, owner_student_id, limit, offset):
        _only_on_dynamodb("the staff request queue")

    def reject_request(self, request_id, reason, actor):
        _only_on_dynamodb("rejecting a request")

    def generate_request(self, request_id, actor, publish=False):
        keys: list[str] = []
        return _run(runtime.generate_request, request_id, actor, publish, keys, object_keys=keys)

    def get_bundle(self, bundle_id, actor):
        return _run(runtime.get_bundle, bundle_id, actor)

    def get_bundle_detail(self, bundle_id, actor):
        _only_on_dynamodb("the staff bundle detail")

    def list_bundles(self, actor, *, status, subject, limit, offset, q=None):
        _only_on_dynamodb("the staff bundle browse")

    def list_assets(self, bundle_id, actor):
        return _run(runtime.list_assets, bundle_id, actor)

    def get_asset_bytes(self, bundle_id, asset_id, actor):
        return _run(runtime.asset_bytes, bundle_id, asset_id, actor)

    def get_frames(self, bundle_id, actor):
        return _run(runtime.get_frames, bundle_id, actor)

    def get_frame_svg(self, bundle_id, ordinal, actor):
        return _run(runtime.frame_svg, bundle_id, ordinal, actor)

    def validate_bundle(self, bundle_id, actor):
        return _run(runtime.validate_bundle, bundle_id, actor)

    def publish_bundle(self, bundle_id, actor):
        return _run(runtime.publish_bundle, bundle_id, actor)

    def retire_bundle(self, bundle_id, reason, actor):
        _only_on_dynamodb("retiring a bundle")

    def reactivate_bundle(self, bundle_id, actor):
        _only_on_dynamodb("reactivating a bundle")

    def delete_bundle(self, bundle_id, actor):
        _only_on_dynamodb("deleting a draft bundle")

    def index_bundle(self, bundle_id, body, actor):
        return _run(runtime.index_bundle, bundle_id, body, actor)

    def search_bundles(self, body, actor, semantic=False):
        return _run(runtime.search, body, actor, semantic=semantic)

    def find_similar(self, bundle_id, body, actor):
        return _run(runtime.similar, bundle_id, body, actor)

    def reindex_bundles(self, body, actor):
        runtime.require_s3_vectors()
        return _run(runtime.reindex_bundles, body, actor)
