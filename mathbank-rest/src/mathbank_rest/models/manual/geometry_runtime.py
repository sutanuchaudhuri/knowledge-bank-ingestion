"""Item models of ``mb-geometry`` for the runtime store (requirement 71 WP8, requirement 70 C4).

They replace the generated models of the same ``(ctx, item_type)``: the migrated data only had the shared ``admin`` owner, so
the generated key patterns accept ``STAFF#<principal>`` partitions only. The runtime also serves learners (``STUDENT#<uuid>``), and
adds the ``RUNREVIEW`` history and the ``AUDIT`` record the design calls for.
"""
from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal
from uuid import UUID

from pydantic import Field, StrictInt, StrictStr

from mathbank_rest.models.base import DdbItem, JsonDoc, S3Ref, UtcDateTime

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
OWNER_PK = f"^(STUDENT#{_UUID}|STAFF#.+)$"


class GeoObject(JsonDoc):
    """Descriptor of a private object: ``bucket`` is absent on objects written before buckets were recorded."""

    bucket: StrictStr | None = None
    object_key: StrictStr
    sha256: StrictStr
    size_bytes: StrictInt


class GeoSceneAssets(JsonDoc):
    frame: GeoObject
    svg: GeoObject


class GeometryScene(DdbItem, ctx="geometry", item_type="SCENE"):
    type: Literal["SCENE"] = "SCENE"
    PK: str = Field(pattern=OWNER_PK)
    SK: str = Field(pattern="^SCENE#[^#]+$")
    created_at: UtcDateTime
    current_version: StrictInt
    owner: StrictStr
    scene_id: StrictStr
    staff_principal: StrictStr | None = None
    student_id: UUID | None = None


class GeometryScenever(DdbItem, ctx="geometry", item_type="SCENEVER"):
    """Immutable: written once with the version number in its key; the head moves, the version never changes."""

    type: Literal["SCENEVER"] = "SCENEVER"
    PK: str = Field(pattern=OWNER_PK)
    SK: str = Field(pattern=r"^SCENE#[^#]+#V#\d+$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"assets", "lineage"})
    assets: GeoSceneAssets | None = None
    created_at: UtcDateTime
    lineage: dict[str, Any] | None = None
    scene_id: StrictStr
    assets_ref: S3Ref | None = None
    lineage_ref: S3Ref | None = None


class GeometryReceipt(DdbItem, ctx="geometry", item_type="RECEIPT"):
    """``version`` is the scene version the request produced; ``ttl`` (30 days) lets DynamoDB expire it."""

    type: Literal["RECEIPT"] = "RECEIPT"
    PK: str = Field(pattern=OWNER_PK)
    SK: str = Field(pattern="^RECEIPT#.+$")
    created_at: UtcDateTime
    key: StrictStr
    request_hash: StrictStr
    scene_id: StrictStr
    version_created_at: UtcDateTime | None = None


class GeometryRun(DdbItem, ctx="geometry", item_type="RUN"):
    """Evidence of one interpretation run (``review`` is the latest decision; the history is in ``RUNREVIEW`` items)."""

    type: Literal["RUN"] = "RUN"
    PK: str = Field(pattern=OWNER_PK)
    SK: str = Field(pattern="^RUN#[^#]+$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"review"})
    created_at: UtcDateTime
    evidence_asset: GeoObject
    evidence_hash: StrictStr
    owner: StrictStr
    review: Any | None = None
    review_count: StrictInt = 0
    review_ref: S3Ref | None = None
    reviewed_at: UtcDateTime | None = None
    reviewed_by: StrictStr | None = None
    run_id: StrictStr
    status: StrictStr | None = None


class GeometryRunreview(DdbItem, ctx="geometry", item_type="RUNREVIEW"):
    type: Literal["RUNREVIEW"] = "RUNREVIEW"
    PK: str = Field(pattern=OWNER_PK)
    SK: str = Field(pattern=r"^RUN#[^#]+#REVIEW#\d{8}$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"review", "note"})
    decision: StrictStr | None = None
    note: StrictStr | None = None
    note_ref: S3Ref | None = None
    review: Any | None = None
    review_ref: S3Ref | None = None
    reviewed_at: UtcDateTime | None = None
    reviewed_by: StrictStr | None = None
    run_id: StrictStr


class GeometryAudit(DdbItem, ctx="geometry", item_type="AUDIT"):
    """Staff mutation audit written in the same transaction as the change (design-only, never emitted by the migration)."""

    type: Literal["AUDIT"] = "AUDIT"
    PK: str = Field(pattern="^AUDIT#GEOMETRY#[0-9]{6}$")
    SK: str = Field(pattern="^[^#]*#[^#]*$")
    action: StrictStr
    actor: StrictStr
    after_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    before_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    target: StrictStr | None = None


ITEM_MODELS = [GeometryAudit, GeometryReceipt, GeometryRun, GeometryRunreview, GeometryScene, GeometryScenever]
GeometryItem = Annotated[
    GeometryAudit | GeometryReceipt | GeometryRun | GeometryRunreview | GeometryScene | GeometryScenever, Field(discriminator="type")]
