"""Write models of ``mb-socratic`` for the Studio store (requirement 71 WP9, design C5).

The generated models describe the 93 migrated items exactly, which makes them too narrow to write new ones: the preview snapshot is
typed as a single ``quiz`` activity, a COMMAND key may only be CREATE/UPDATE, a review has no item at all. The refinements below
widen the generated models (unregistered subclasses, like ``FeedbackAudit``, so the registry keeps describing migrated data) and
register the two item types the design adds: STRATEGY_REVIEW and REVIEW_HEAD. Every migrated item still parses.
"""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import Field, StrictInt, StrictStr, model_validator

from mathbank_rest.models.base import DdbItem, UtcDateTime
from mathbank_rest.models.ddb.socratic import (
    SocraticCommand,
    SocraticPreview,
    SocraticPreviewEvent,
    SocraticPreviewIdemp,
    SocraticRevision,
    SocraticStrategy,
    SocraticWorkflow,
)


class WorkflowItem(SocraticWorkflow):
    """A draft pointer. ``archived_at`` set = archived (ORC-E03): the owner list moves to the ``ARCHIVED#`` prefix."""

    archived_at: UtcDateTime | None = None
    archived_by: StrictStr | None = None


class RevisionItem(SocraticRevision):
    """Immutable revision: ``program`` and ``dependencies`` stay plain JSON (validated by the Program contract in the store)."""

    program: dict[str, Any] | None = None
    dependencies: dict[str, Any] | None = None
    problem_id: StrictStr | None = None
    solution_id: UUID | None = None
    solution_revision: StrictInt | None = None
    route_release_id: UUID | None = None


class CommandItem(SocraticCommand):
    """Idempotency receipt of CREATE, UPDATE, ARCHIVE, REACTIVATE and REVIEW commands."""

    SK: str = Field(pattern=r"^CMD#(CREATE|UPDATE|ARCHIVE|REACTIVATE|REVIEW)#.+$")
    content_hash: StrictStr | None = None
    revision: StrictInt | None = None
    workflow_id: UUID | None = None
    review_id: StrictStr | None = None


class PreviewItem(SocraticPreview):
    """The CHECKs of ``orchestration.socratic_preview`` as validators: status, hint level 0-5, feedback up to 12000 characters."""

    activity_snapshot: dict[str, Any] | None = None
    status: Literal["ACTIVE", "COMPLETE"]
    hint_level: StrictInt = Field(ge=0, le=5)
    feedback: StrictStr | None = Field(default=None, max_length=12000)
    synthetic: Literal[True]


class PreviewEventItem(SocraticPreviewEvent):
    """ORC-S06: action and outcome vocabularies, and START <=> no idempotency key (every other action carries one)."""

    action: Literal["START", "RESPOND", "ASSIST", "REVEAL", "TRANSITION", "CLOSE"]
    outcome: Literal["ALWAYS", "SUCCESS", "RETRY", "UNCERTAIN"] | None = None
    idempotency_key: StrictStr | None = None
    evidence: dict[str, Any] | None = None
    response: dict[str, Any] | None = None
    result: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _start_has_no_key(self) -> PreviewEventItem:
        if (self.action == "START") != (self.idempotency_key is None):
            raise ValueError("a START event has no idempotency key and every other action has one")
        return self


class PreviewIdempItem(SocraticPreviewIdemp):
    SK: str = Field(pattern=r"^IDEMP#.+$")
    idempotency_key: StrictStr


class StrategyItem(SocraticStrategy):
    """Seeded and immutable; only ``REVIEW#`` and ``REVIEW_HEAD`` items are ever added to its partition."""


class StrategyReview(DdbItem, ctx="socratic", item_type="STRATEGY_REVIEW"):
    type: Literal["STRATEGY_REVIEW"] = "STRATEGY_REVIEW"
    PK: str = Field(pattern=r"^STRATEGY#[^#]*$")
    SK: str = Field(pattern=r"^REVIEW#.+$")
    review_id: StrictStr
    strategy_code: StrictStr
    decision: Literal["APPROVED", "REJECTED", "NEEDS_CHANGES"]
    reviewer_id: StrictStr
    notes: StrictStr | None = None
    decided_at: UtcDateTime


class StrategyReviewHead(DdbItem, ctx="socratic", item_type="REVIEW_HEAD"):
    type: Literal["REVIEW_HEAD"] = "REVIEW_HEAD"
    PK: str = Field(pattern=r"^STRATEGY#[^#]*$")
    SK: str = Field(pattern=r"^REVIEW_HEAD$")
    review_id: StrictStr
    latest_decision: Literal["APPROVED", "REJECTED", "NEEDS_CHANGES"]
    decided_at: UtcDateTime
