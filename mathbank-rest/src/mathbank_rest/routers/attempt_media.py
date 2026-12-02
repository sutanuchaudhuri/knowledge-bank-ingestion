"""Authenticated, version-checked multimodal submission commands and private assets.

All state goes through ``stores.get_store("media")`` (flag ``MEDIA_STORE``). Bytes stay in the private object store and are
served here, after the ownership check, never through a public or presigned URL.
"""

from __future__ import annotations

import logging
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from mathbank_rest import media_processing, object_store, stores
from mathbank_rest.attempt_media_models import Assessment, Override, Step, Transcript, Versioned
from mathbank_rest.routers.fluid import staff_or_student
from mathbank_rest.stores.media.errors import MediaError

router = APIRouter(prefix="/v1/attempt-media", tags=["multimodal-attempts"])
log = logging.getLogger(__name__)
TRANSCRIBE_IMAGE = media_processing.transcribe_image
TRANSCRIBE_SPEECH = media_processing.transcribe_speech
SEGMENT = media_processing.segment
ANALYSE = media_processing.analyse
Actor = Annotated[dict, Depends(staff_or_student)]


def store():
    return stores.get_store("media")


def run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except MediaError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None


class SubmissionIn(BaseModel):
    problem_ref: str = Field(min_length=1, max_length=200)


@router.post("/submissions", status_code=201)
def create(body: SubmissionIn, actor: Actor):
    if actor["role"] != "STUDENT":
        raise HTTPException(403, detail={"code": "STUDENT_SUBMISSION_REQUIRED"})
    return run(store().create_submission, actor, body.problem_ref)


@router.get("/submissions")
def listing(actor: Actor, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)):
    return run(store().list_submissions, actor, limit, offset)


@router.get("/submissions/{sid}")
def get(sid: UUID, actor: Actor):
    return run(store().get_submission, sid, actor)


@router.delete("/submissions/{sid}")
def withdraw(sid: UUID, actor: Actor):
    """AMD-E01: the owner (or staff) deletes a submission and its stored media; approved attempts are kept."""
    try:
        return run(store().withdraw_submission, sid, actor)
    except (OSError, RuntimeError):
        raise HTTPException(503, detail={"code": "OBJECT_STORAGE_UNAVAILABLE"}) from None


@router.get("/submissions/{sid}/events")
def events(sid: UUID, actor: Actor, after_sequence: int = Query(0, ge=0)):
    return {"events": run(store().list_events, sid, actor, after_sequence)}


@router.post("/submissions/{sid}/assets", status_code=201)
async def upload(
    sid: UUID,
    request: Request,
    actor: Actor,
    expected_version: int = Query(ge=1),
    filename: str = Query("upload", max_length=200),
):
    media = store()
    run(media.get_submission_head, sid, actor, expected_version)
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > media_processing.MAX_BYTES:
            raise HTTPException(413, detail={"code": "MEDIA_SIZE_LIMIT"})
    try:
        info = media_processing.media_info(bytes(data), request.headers.get("content-type", ""))
        stored = object_store.put_bytes(bytes(data), info["suffix"])
    except MediaError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None
    except (OSError, RuntimeError):
        raise HTTPException(503, detail={"code": "OBJECT_STORAGE_UNAVAILABLE"}) from None
    try:
        return run(media.add_asset, sid, actor, expected_version, info, stored)
    except Exception:
        # Cross-store writes are not atomic; remove only this unreferenced upload.
        try:
            object_store.delete_object(stored["object_key"])
        except (OSError, RuntimeError):
            log.error("Unreferenced media object cleanup failed")
        raise


@router.get("/submissions/{sid}/assets/{aid}/content")
def content(sid: UUID, aid: UUID, actor: Actor):
    asset = run(store().get_asset, sid, aid, actor)
    try:
        data = object_store.read_bytes(asset["object_key"])
    except (OSError, RuntimeError):
        raise HTTPException(503, detail={"code": "OBJECT_STORAGE_UNAVAILABLE"}) from None
    return Response(
        data,
        media_type=asset["mime_type"],
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/submissions/{sid}/assets/{aid}/pages/{page}")
def pdf_page(sid: UUID, aid: UUID, page: int, actor: Actor):
    asset = run(store().get_asset, sid, aid, actor)
    if asset["asset_type"] not in ("IMAGE", "PDF") or not 1 <= page <= (asset["page_count"] or 1):
        raise HTTPException(404, detail={"code": "PAGE_NOT_FOUND"})
    try:
        data = object_store.read_bytes(asset["object_key"])
        png = next(png for number, png in media_processing.raster_pages(data, asset) if number == page)
    except (OSError, RuntimeError):
        raise HTTPException(503, detail={"code": "OBJECT_STORAGE_UNAVAILABLE"}) from None
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})


def _failure(media, sid, actor, expected, code):
    run(media.record_failure, sid, actor, expected, code)


@router.post("/submissions/{sid}/process")
def process(sid: UUID, body: Versioned, actor: Actor):
    """Explicit paid transcription request. Errors preserve uploads for manual review."""
    media = store()
    view = run(media.begin_processing, sid, actor, body.expected_version)
    try:
        regions, lines, machine = [], [], []
        originals = [a for a in view["assets"] if a["role"] == "ORIGINAL" and not a["purged_at"]]
        if not originals:
            raise MediaError(422, "UPLOAD_MEDIA_FIRST")
        for asset in originals:
            full = run(media.get_asset, sid, asset["media_asset_id"], actor)
            data = object_store.read_bytes(full["object_key"])
            if asset["asset_type"] in ("IMAGE", "PDF"):
                new_regions, new_lines = TRANSCRIBE_IMAGE(data, asset)
            elif asset["asset_type"] == "AUDIO":
                new_regions, new_lines = TRANSCRIBE_SPEECH(data, asset)
            else:
                audio, frames = media_processing.video_derivatives(data)
                speech_asset = {**asset, "mime_type": "audio/wav"}
                new_regions, new_lines = (
                    TRANSCRIBE_SPEECH(audio, speech_asset) if audio is not None else ([], [])
                )
                for timestamp, png in frames:
                    stored = object_store.put_bytes(png, ".png")
                    info = {"asset_type": "IMAGE", "mime_type": "image/png", "page_count": 1, "duration_ms": None}
                    try:
                        frame_asset = run(media.add_keyframe, sid, actor, body.expected_version, info, stored,
                                          str(asset["media_asset_id"]), timestamp)
                    except Exception:
                        object_store.delete_object(stored["object_key"])
                        raise
                    frame_regions, frame_lines = TRANSCRIBE_IMAGE(png, frame_asset)
                    temporal_id = str(uuid4())
                    if frame_lines:
                        new_regions.append(
                            {
                                "region_id": temporal_id,
                                "media_asset_id": str(asset["media_asset_id"]),
                                "start_ms": timestamp,
                                "end_ms": min(asset["duration_ms"], timestamp + 1),
                                "region_type": "KEYFRAME",
                                "reading_order": len(new_regions),
                                "confidence": 1,
                            }
                        )
                        for line in frame_lines:
                            line["evidence_ids"].append(temporal_id)
                    new_regions.extend(frame_regions)
                    new_lines.extend(frame_lines)
            regions.extend(new_regions)
            lines.extend(new_lines)
            machine.append(
                {"asset_id": str(asset["media_asset_id"]), "regions": new_regions, "lines": new_lines}
            )
            run(media.record_progress, sid, actor, body.expected_version,
                {"media_asset_id": str(asset["media_asset_id"]), "lines_ready": len(lines)})
        transcript = SEGMENT(regions, lines, body.expected_version)
        return run(media.save_transcript, sid, actor, transcript, machine=machine, profile=media_processing.MODEL)
    except HTTPException as exc:
        if exc.status_code != 409:
            _failure(media, sid, actor, body.expected_version, "TRANSCRIPTION_RESULT_INVALID")
        raise
    except Exception as exc:  # noqa: BLE001 - persist an explicit failed stage without logging private output
        code = exc.code if isinstance(exc, MediaError) else "TRANSCRIPTION_UNAVAILABLE"
        log.warning("Multimodal transcription failed (%s)", type(exc).__name__)
        _failure(media, sid, actor, body.expected_version, code)
        raise HTTPException(
            exc.status_code if isinstance(exc, MediaError) else 502,
            detail={"code": code, "manual_review_available": True},
        ) from None


@router.get("/submissions/{sid}/transcription")
def transcription(sid: UUID, actor: Actor):
    return run(store().get_submission, sid, actor)


@router.put("/submissions/{sid}/transcription")
def replace(sid: UUID, body: Transcript, actor: Actor):
    if actor["role"] != "STUDENT":
        raise HTTPException(403, detail={"code": "STUDENT_EDIT_REQUIRED"})
    return run(store().save_transcript, sid, actor, body)


class StepPatch(Versioned):
    plain_text: str | None = Field(default=None, max_length=4000)
    latex_text: str | None = Field(default=None, max_length=8000)


@router.patch("/submissions/{sid}/transcription/steps/{step_id}")
def patch(sid: UUID, step_id: UUID, body: StepPatch, actor: Actor):
    view = run(store().get_submission, sid, actor)
    steps = [Step.model_validate({k: s[k] for k in Step.model_fields}) for s in view["steps"]]
    step = next((s for s in steps if s.step_id == step_id), None)
    if step is None:
        raise HTTPException(404, detail={"code": "STEP_NOT_FOUND"})
    for name in ("plain_text", "latex_text"):
        if getattr(body, name) is not None:
            setattr(step, name, getattr(body, name))
    return replace(sid, Transcript(expected_version=body.expected_version, steps=steps), actor)


@router.post("/submissions/{sid}/approve")
def approve(sid: UUID, body: Versioned, actor: Actor):
    return run(store().approve, sid, actor, body.expected_version)


class Merge(Versioned):
    step_ids: list[UUID] = Field(min_length=2, max_length=100)


@router.post("/submissions/{sid}/transcription/merge")
def merge(sid: UUID, body: Merge, actor: Actor):
    view = run(store().get_submission, sid, actor)
    selected = set(map(str, body.step_ids))
    positions = [i for i, s in enumerate(view["steps"]) if str(s["step_id"]) in selected]
    if (
        not positions
        or len(positions) != len(body.step_ids)
        or positions != list(range(min(positions), max(positions) + 1))
    ):
        raise HTTPException(422, detail={"code": "MERGE_REQUIRES_ADJACENT_UNIQUE_STEPS"})
    group = [view["steps"][i] for i in positions]
    combined = {k: group[0][k] for k in Step.model_fields}
    combined.update(
        plain_text="\n".join(s["plain_text"] for s in group),
        latex_text="\n".join(s["latex_text"] for s in group),
        confidence=min(s["confidence"] for s in group),
        evidence_ids=list(dict.fromkeys(str(e) for s in group for e in s["evidence_ids"])),
    )
    steps = view["steps"][: positions[0]] + [combined] + view["steps"][positions[-1] + 1 :]
    return replace(
        sid,
        Transcript(
            expected_version=body.expected_version,
            steps=[
                {**{k: s[k] for k in Step.model_fields}, "ordinal": i}
                for i, s in enumerate(steps, 1)
            ],
        ),
        actor,
    )


class Split(Versioned):
    step_id: UUID
    parts: list[Step] = Field(min_length=2, max_length=10)


@router.post("/submissions/{sid}/transcription/split")
def split(sid: UUID, body: Split, actor: Actor):
    view = run(store().get_submission, sid, actor)
    position = next(
        (i for i, s in enumerate(view["steps"]) if str(s["step_id"]) == str(body.step_id)), None
    )
    if position is None:
        raise HTTPException(404, detail={"code": "STEP_NOT_FOUND"})
    parts = [part.model_dump(mode="json") for part in body.parts]
    steps = view["steps"][:position] + parts + view["steps"][position + 1 :]
    return replace(
        sid,
        Transcript(
            expected_version=body.expected_version,
            steps=[
                {**{k: s[k] for k in Step.model_fields}, "ordinal": i}
                for i, s in enumerate(steps, 1)
            ],
        ),
        actor,
    )


@router.get("/attempts/{aid}/steps")
def approved_steps(aid: UUID, actor: Actor):
    return run(store().get_approved_steps, aid, actor)


@router.get("/attempts/{aid}/steps/{step_id}/assessment")
@router.get("/attempts/{aid}/steps/{step_id}/visual")
def approved_assessment(aid: UUID, step_id: UUID, actor: Actor):
    return run(store().get_approved_assessment, aid, step_id, actor)


@router.post("/submissions/{sid}/analyse")
def analyse(sid: UUID, body: Versioned, actor: Actor):
    """Explicit paid alignment then critique; uncertainty does not change mastery."""
    media = store()
    view = run(media.begin_processing, sid, actor, body.expected_version, True)
    try:
        canonical = run(media.get_canonical_context, view["problem_id"])
        assessed = ANALYSE(view, canonical)
        return run(media.save_assessments, sid, actor, body.expected_version, assessed)
    except HTTPException as exc:
        if exc.status_code != 409:
            _failure(media, sid, actor, body.expected_version, "ANALYSIS_RESULT_INVALID")
        raise
    except Exception as exc:  # noqa: BLE001 - persist failure without disclosing provider data
        code = exc.code if isinstance(exc, MediaError) else "ANALYSIS_UNAVAILABLE"
        log.warning("Multimodal analysis failed (%s)", type(exc).__name__)
        _failure(media, sid, actor, body.expected_version, code)
        raise HTTPException(
            exc.status_code if isinstance(exc, MediaError) else 502,
            detail={"code": code, "approved_attempt_preserved": True},
        ) from None


@router.post("/submissions/{sid}/override")
def override(sid: UUID, body: Override, actor: Actor):
    if actor["role"] != "ADMIN":
        raise HTTPException(403, detail={"code": "INSTRUCTOR_REQUIRED"})
    media = store()
    view = run(media.get_submission, sid, actor)
    step = next((s for s in view["steps"] if str(s["step_id"]) == str(body.step_id)), None)
    if not step:
        raise HTTPException(404, detail={"code": "STEP_NOT_FOUND"})
    result = Assessment(
        step_id=body.step_id,
        correctness=body.correctness,
        why=body.why,
        next_action=body.next_action,
        alignment_type=body.alignment_type,
        confidence=1,
        evidence_ids=step["evidence_ids"],
    )
    return run(media.save_assessments, sid, actor, body.expected_version, [result], source="INSTRUCTOR")


@router.delete("/submissions/{sid}/assets/{aid}")
def purge(sid: UUID, aid: UUID, actor: Actor):
    try:
        return run(store().purge_asset, sid, aid, actor)
    except (OSError, RuntimeError):
        raise HTTPException(503, detail={"code": "OBJECT_STORAGE_UNAVAILABLE"}) from None
