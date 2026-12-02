"""Shared fixtures for the WP8 tests (media, artifacts, geometry): moto tables shaped like the real ones, an in-memory private
object store, and the content seed of ``test_wp5_solve``.

The real GSIs project only some attributes (mathbank-db/aws/dynamo/specs/media.py ``include_gsis``); the moto tables mirror that so
a typed query through a GSI fails here exactly as it would on the real table.
"""
from __future__ import annotations

import hashlib
import uuid

import pytest

from mathbank_rest import object_store
from mathbank_rest.config import settings
from mathbank_rest.stores import ddb as toolkit

SUBMISSION_LIST = ["submission_id", "problem_id", "canonical_code", "status", "transcription_version", "approved_version", "created_at"]
PROJECTIONS = {
    ("media", "GSI1"): SUBMISSION_LIST,
    ("media", "GSI2"): SUBMISSION_LIST + ["student_id", "error_code"],
    ("artifacts", "GSI2"): ["subject", "topic", "title", "summary", "status", "owner_student_id", "difficulty_band", "asset_types"],
    ("geometry", "GSI1"): ["scene_id", "current_version", "created_at", "run_id", "review", "status"],
    ("geometry", "GSI2"): ["owner", "run_id", "created_at", "review", "status"],
}
WP8_CONTEXTS = ("media", "artifacts", "geometry")


def create_wp8_tables(client, env: str = "ut") -> None:
    for ctx in WP8_CONTEXTS:
        gsis = []
        for g in ("GSI1", "GSI2"):
            names = PROJECTIONS.get((ctx, g))
            projection = {"ProjectionType": "INCLUDE", "NonKeyAttributes": names} if names else {"ProjectionType": "ALL"}
            gsis.append({"IndexName": g, "KeySchema": [{"AttributeName": f"{g}PK", "KeyType": "HASH"},
                                                       {"AttributeName": f"{g}SK", "KeyType": "RANGE"}], "Projection": projection})
        client.create_table(
            TableName=f"mb-{ctx}-{env}",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=gsis, BillingMode="PAY_PER_REQUEST")


class MemoryObjects:
    """Stands in for ``object_store``: write-once private bytes keyed like the real store."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def put_bytes(self, data: bytes, suffix: str) -> dict:
        key = f"{uuid.uuid4().hex}.{suffix.removeprefix('.')}"
        self.data[key] = data
        return {"object_key": key, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}

    def read_bytes(self, key: str) -> bytes:
        try:
            return self.data[key]
        except KeyError:
            raise OSError("missing object") from None

    def delete_object(self, key: str) -> None:
        self.data.pop(key, None)
        self.deleted.append(key)


@pytest.fixture()
def objects(monkeypatch) -> MemoryObjects:
    mem = MemoryObjects()
    for name in ("put_bytes", "read_bytes", "delete_object"):
        monkeypatch.setattr(object_store, name, getattr(mem, name))
    return mem


@pytest.fixture()
def wp8(content_table, objects, monkeypatch):
    """moto: media, artifacts and geometry tables next to learner, exam and content; objects in memory; content store on AWS."""
    create_wp8_tables(content_table)
    monkeypatch.setattr(settings, "content_store", "dynamodb")
    monkeypatch.setattr(settings, "learner_store", "dynamodb")
    from mathbank_rest.stores.artifacts import dynamodb as artifacts_dynamodb
    from mathbank_rest.stores.geometry import dynamodb as geometry_dynamodb
    from mathbank_rest.stores.media import dynamodb as media_dynamodb

    for module in (media_dynamodb, artifacts_dynamodb, geometry_dynamodb):
        monkeypatch.setattr(module, "_bucket", lambda: "mathbank-runtime-ut")           # never read the repository .env
    toolkit.client("s3")
    return objects


def info_image(pages: int = 1) -> dict:
    return {"asset_type": "IMAGE", "mime_type": "image/png", "page_count": pages, "duration_ms": None, "suffix": "png"}


def new_student() -> dict:
    return {"role": "STUDENT", "student_id": str(uuid.uuid4())}


ADMIN = {"role": "ADMIN", "student_id": None, "actor_id": "staff-1"}
