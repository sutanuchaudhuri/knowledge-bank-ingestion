"""Partial-projection and refinement models used by the WP8 stores (media, artifacts, geometry).

The real GSIs project only some attributes (``mathbank-db/aws/dynamo/specs/media.py``), so a listing reads the projection
model, never the full item model. These classes are not registered (no ``ctx``/``item_type`` keywords); ``CTX`` tells
``stores.typed.query`` which table to read.
"""
from __future__ import annotations

from typing import Any, ClassVar, Literal
from uuid import UUID

from pydantic import Field, StrictInt, StrictStr

from mathbank_rest.models.base import DdbItem, UtcDateTime


class MediaSubmissionRow(DdbItem):
    """GSI1 / GSI2 of ``mb-media`` as projected (INCLUDE): the learner listing and the admin triage columns."""

    CTX: ClassVar[str] = "media"
    type: Literal["SUBMISSION"] = "SUBMISSION"
    submission_id: UUID
    problem_id: UUID
    canonical_code: StrictStr | None = None
    status: StrictStr
    transcription_version: StrictInt
    approved_version: StrictInt
    created_at: UtcDateTime
    student_id: UUID | None = None          # GSI2 only
    error_code: StrictStr | None = None     # GSI2 only


class ArtifactRequestRow(DdbItem):
    """``mb-artifacts`` GSI2 (request queue) as projected: no ``spec`` and no ids, which live in the sort key."""

    CTX: ClassVar[str] = "artifacts"
    type: Literal["ARTREQ"] = "ARTREQ"
    subject: StrictStr
    topic: StrictStr
    status: StrictStr
    owner_student_id: UUID | None = None


class ArtifactTagRow(DdbItem):
    """``mb-artifacts`` GSI2 (tag filter) as projected: the BUNDLETAG item's partition key names the bundle."""

    CTX: ClassVar[str] = "artifacts"
    type: Literal["BUNDLETAG"] = "BUNDLETAG"
    subject: StrictStr | None = None
    status: StrictStr | None = None
    difficulty_band: StrictStr | None = None


class GeometrySceneRow(DdbItem):
    """``mb-geometry`` GSI1 listing row of a SCENE."""

    CTX: ClassVar[str] = "geometry"
    type: Literal["SCENE"] = "SCENE"
    scene_id: StrictStr
    current_version: StrictInt
    created_at: UtcDateTime


class GeometryRunRow(DdbItem):
    """``mb-geometry`` GSI1 / GSI2 listing row of a RUN (``review`` is the latest decision document)."""

    CTX: ClassVar[str] = "geometry"
    type: Literal["RUN"] = "RUN"
    run_id: StrictStr
    created_at: UtcDateTime
    review: Any | None = None
    status: StrictStr | None = None
    owner: StrictStr | None = Field(default=None)
