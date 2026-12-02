"""Authenticated artifact commands. Mount this router in the service's main application.

Requests accept ArtifactPlan (subject/topic/title and typed elements, optional overlays/frames).
Generation returns a bundle ID; assets return authenticated content_path values, never store keys.
Frames are reset-to-base declarative actions with stable element IDs and step/explanation metadata.
Students own requests and read published bundles; staff alone generate, publish and index bundles.
Semantic calls accept a supplied 1536-vector or explicit generate_embedding=true (staff only when search runs on
S3 Vectors). Missing eligible index vectors/provider output are reported UNAVAILABLE, never replaced with lexical
results. ``admin_router`` (/v1/admin/artifacts) carries the staff-only bulk reindex into S3 Vectors.
"""

from __future__ import annotations

import json
import math
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import Field

from mathbank_rest import artifact_runtime as runtime
from mathbank_rest import object_store, security, stores
from mathbank_rest.routers.fluid import staff_or_student

router = APIRouter(prefix="/v1/artifacts", tags=["artifacts"])
admin_router = APIRouter(prefix="/v1/admin/artifacts", tags=["artifacts"])
Actor = Annotated[dict, Depends(staff_or_student)]
StaffActor = Annotated[security.Actor, Depends(security.require_admin_api_key)]


class GeometryPreview(runtime.ArtifactPlan):
    incircle_triangles: list[
        Annotated[list[runtime.Identifier], Field(min_length=3, max_length=3)]
    ] = Field(default_factory=list, max_length=8)


@router.post("/preview")
def preview(body: runtime.ArtifactPlan, actor: Actor) -> dict:
    try:
        generated = runtime.generate(body)
    except runtime.ArtifactError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from None
    return {
        "validation": generated["validation"],
        "rule_profile_id": generated["rule_profile_id"],
        "markdown_block": "```artifact-preview\n"
        + json.dumps(body.model_dump(mode="json"))
        + "\n```",
    }


@router.post("/preview/content")
def preview_content(body: runtime.ArtifactPlan, actor: Actor,
                    frame: Annotated[int | None, Query(ge=0, le=127)] = None) -> Response:
    try:
        generated = runtime.generate(body)
        svg = runtime.render_generated_frame(body, generated, frame)
    except runtime.ArtifactError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from None
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


def _geometry_preview(body: GeometryPreview, frame: int | None = None) -> dict:
    if body.subject != "GEOMETRY":
        raise HTTPException(422, detail={"code": "GEOMETRY_REQUIRED"})
    points = {p.id: p for p in body.elements if isinstance(p, runtime.Point)}
    elements = list(body.elements)
    for index, triangle in enumerate(body.incircle_triangles):
        if len(set(triangle)) != 3 or any(identifier not in points for identifier in triangle):
            raise HTTPException(422, detail={"code": "INVALID_INCIRCLE_TRIANGLE"})
        a, b, c = [points[identifier] for identifier in triangle]
        sides = [
            math.hypot(b.x - c.x, b.y - c.y),
            math.hypot(a.x - c.x, a.y - c.y),
            math.hypot(a.x - b.x, a.y - b.y),
        ]
        perimeter = sum(sides)
        twice_area = abs((b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x))
        if twice_area < 1 or perimeter == 0:
            raise HTTPException(422, detail={"code": "DEGENERATE_INCIRCLE_TRIANGLE"})
        elements.append(
            runtime.Circle(
                kind="CIRCLE",
                id=f"incircle_{index + 1}",
                cx=sum(p.x * s for p, s in zip((a, b, c), sides)) / perimeter,
                cy=sum(p.y * s for p, s in zip((a, b, c), sides)) / perimeter,
                radius=twice_area / perimeter,
            )
        )
    payload = body.model_dump(exclude={"incircle_triangles"})
    payload["elements"] = [element.model_dump() for element in elements]
    try:
        plan = runtime.ArtifactPlan.model_validate(payload)
        generated = runtime.generate(plan)
        generated["preview_svg"] = runtime.render_generated_frame(plan, generated, frame)
        return generated
    except runtime.ArtifactError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from None


@router.post("/geometry-preview")
def geometry_preview(body: GeometryPreview, actor: Actor) -> dict:
    """Private, ephemeral drawing; never publishes, stores, or calls a paid provider."""
    generated = _geometry_preview(body)
    return {
        "validation": generated["validation"],
        "rule_profile_id": generated["rule_profile_id"],
        "markdown_block": "```geometry-artifact\n"
        + json.dumps(body.model_dump(mode="json"))
        + "\n```",
    }


@router.post("/geometry-preview/content")
def geometry_preview_content(body: GeometryPreview, actor: Actor,
                             frame: Annotated[int | None, Query(ge=0, le=127)] = None) -> Response:
    generated = _geometry_preview(body, frame)
    svg = generated["preview_svg"]
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/embedding-profile")
def embedding_profile(actor: Actor) -> dict:
    try:
        return {"status": "AVAILABLE", **runtime.embedding_profile()}
    except runtime.ArtifactError as exc:
        return {"status": "UNAVAILABLE", "reason": exc.code}


def store():
    return stores.get_store("artifacts")


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except runtime.ArtifactError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from None
    except object_store.ObjectStoreError as exc:
        raise HTTPException(
            status_code=503, detail={"code": "OBJECT_STORE_UNAVAILABLE", "message": str(exc)}
        ) from None


@router.post("/requests", status_code=201)
def request_artifact(body: runtime.ArtifactPlan, actor: Actor) -> dict:
    return _run(store().create_request, body, actor)


@router.get("/requests")
def my_requests(
    actor: Actor, limit: Annotated[int, Query(ge=1, le=100)] = 25, offset: Annotated[int, Query(ge=0)] = 0
) -> dict:
    """ART-E06: the caller's own requests, newest first."""
    return _run(store().list_requests, actor, limit, offset)


@router.get("/requests/{request_id}")
def get_request(request_id: UUID, actor: Actor) -> dict:
    return _run(store().get_request, request_id, actor)


def _staff(staff: security.Actor) -> dict:
    return {"role": "ADMIN", "student_id": None, "actor_id": staff.id}


@router.post("/requests/{request_id}/generate")
def generate(
    request_id: UUID, body: runtime.GenerateBody,
    staff: StaffActor,
) -> dict:
    return _run(store().generate_request, request_id, _staff(staff), body.publish)


@router.get("/bundles/{bundle_id}")
def get_bundle(bundle_id: UUID, actor: Actor) -> dict:
    return _run(store().get_bundle, bundle_id, actor)


@router.get("/bundles/{bundle_id}/assets")
def assets(bundle_id: UUID, actor: Actor) -> dict:
    rows = _run(store().list_assets, bundle_id, actor)
    for row in rows:
        row["content_path"] = (
            f"/v1/artifacts/bundles/{bundle_id}/assets/{row['artifact_asset_id']}/content"
        )
    return {"assets": rows}


@router.get("/bundles/{bundle_id}/assets/{asset_id}/content")
def asset_content(bundle_id: UUID, asset_id: UUID, actor: Actor) -> Response:
    metadata, data = _run(store().get_asset_bytes, bundle_id, asset_id, actor)
    return Response(
        content=data,
        media_type=metadata["mime_type"],
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": f'inline; filename="{asset_id}.{metadata["render_format"].lower()}"',
        },
    )


@router.get("/bundles/{bundle_id}/frames")
def frames(bundle_id: UUID, actor: Actor) -> dict:
    return _run(store().get_frames, bundle_id, actor)


@router.get("/bundles/{bundle_id}/frames/{ordinal}/content")
def frame_content(
    bundle_id: UUID, ordinal: Annotated[int, Path(ge=0, le=127)], actor: Actor
) -> Response:
    data = _run(store().get_frame_svg, bundle_id, ordinal, actor)
    return Response(
        content=data,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.post("/validate")
def validate(body: runtime.ArtifactPlan, actor: Actor) -> dict:
    return runtime.validate_plan(body)


@router.post("/bundles/{bundle_id}/validate")
def validate_bundle(bundle_id: UUID, actor: Actor) -> dict:
    return _run(store().validate_bundle, bundle_id, actor)


@router.post("/bundles/{bundle_id}/publish")
def publish(
    bundle_id: UUID, staff: StaffActor
) -> dict:
    return _run(store().publish_bundle, bundle_id, _staff(staff))


@router.post("/bundles/{bundle_id}/index")
def index(
    bundle_id: UUID, body: runtime.IndexBody,
    staff: StaffActor,
) -> dict:
    return _run(store().index_bundle, bundle_id, body, _staff(staff))


@router.post("/search")
def search(body: runtime.SearchBody, actor: Actor) -> dict:
    return _run(store().search_bundles, body, actor)


@router.post("/search/semantic")
def semantic_search(body: runtime.SearchBody, actor: Actor) -> dict:
    return _run(store().search_bundles, body, actor, semantic=True)


@router.post("/bundles/{bundle_id}/similar")
def similar(bundle_id: UUID, body: runtime.SearchBody, actor: Actor) -> dict:
    return _run(store().find_similar, bundle_id, body, actor)


@admin_router.post("/bundles/reindex")
def reindex(staff: StaffActor, body: runtime.ReindexBody | None = None) -> dict:
    """Copy stored bundle embeddings into the S3 Vectors artifact index (batched). 409 while search is on pgvector."""
    return _run(store().reindex_bundles, body or runtime.ReindexBody(), _staff(staff))


@admin_router.get("/requests")
def admin_requests(
    staff: StaffActor,
    status: Annotated[str | None, Query(pattern="^(REQUESTED|GENERATED|REJECTED|FAILED)$")] = None,
    subject: runtime.Subject | None = None,
    owner_student_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """ART-E02: the staff queue."""
    return _run(store().list_admin_requests, _staff(staff), status=status, subject=subject,
                owner_student_id=None if owner_student_id is None else str(owner_student_id), limit=limit, offset=offset)


class Reason(runtime.Domain):
    reason: Annotated[str, Field(min_length=1, max_length=2000)]


@admin_router.post("/requests/{request_id}/reject")
def reject_request(request_id: UUID, body: Reason, staff: StaffActor) -> dict:
    """ART-E03."""
    return _run(store().reject_request, request_id, body.reason, _staff(staff))


@admin_router.get("/bundles")
def admin_bundles(
    staff: StaffActor,
    status: Annotated[str | None, Query(pattern="^(DRAFT|PUBLISHED|RETIRED)$")] = None,
    subject: runtime.Subject | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """ART-E04: every bundle, any status; ``q`` matches title, topic and summary."""
    return _run(store().list_bundles, _staff(staff), status=status, subject=subject, q=q, limit=limit, offset=offset)


@admin_router.get("/bundles/{bundle_id}")
def admin_bundle(bundle_id: UUID, staff: StaffActor) -> dict:
    """ART-E05: the bundle with its lineage and validation history."""
    return _run(store().get_bundle_detail, bundle_id, _staff(staff))


@admin_router.post("/bundles/{bundle_id}/retire")
def retire_bundle(bundle_id: UUID, body: Reason, staff: StaffActor) -> dict:
    """ART-E01: a published bundle leaves search and learner reads, reversibly."""
    return _run(store().retire_bundle, bundle_id, body.reason, _staff(staff))


@admin_router.post("/bundles/{bundle_id}/reactivate")
def reactivate_bundle(bundle_id: UUID, staff: StaffActor) -> dict:
    return _run(store().reactivate_bundle, bundle_id, _staff(staff))


@admin_router.delete("/bundles/{bundle_id}")
def delete_bundle(bundle_id: UUID, staff: StaffActor) -> dict:
    """ART-E09: delete a draft that has no derived bundles, with its objects and vector."""
    return _run(store().delete_bundle, bundle_id, _staff(staff))
