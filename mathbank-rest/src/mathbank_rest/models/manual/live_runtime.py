"""Refined item models of ``mb-live`` for the live runtime (requirement 71 WP7, design C3).

Subclasses of the generated models with the same ``ctx``/``item_type`` keywords replace them in ``ITEM_MODELS``. Each
refinement still accepts every item the migration wrote (``mathbank-db/aws/dynamo/specs/live.py``) and additionally
the shapes new code creates: a session that has not started yet, an activity whose policy is not ``correct_option``,
free-form widget specs, ungraded responses. Item types that had no live rows when the models were generated (ACTDEF,
REC, TAKEOVER, RESPHIST, PLAN, PLANKEY_*, CHAT, MSG, PATCH) are written here from the migration transforms and the design.

``PLAN.version`` is the plan's own version number (GSI1 sort key ``V#<ver6>``), not the optimistic-concurrency counter:
plans use ``revision`` for that (design C3 §3), so plan writes never go through ``ddb.cas_update``.
"""
from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt, StrictStr

from mathbank_rest.models.base import DdbItem, S3Ref, UtcDateTime
from mathbank_rest.models.ddb.live import (
    LiveAct,
    LiveCmd,
    LiveJoincode,
    LivePart,
    LiveResp,
    LiveSeq,
    LiveSession,
    LiveStaff,
    LiveTopicrun,
    LiveWidget,
    LiveWspec,
)

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_SESSION_PK = f"^SESSION#{_UUID}$"

SessionStatus = Literal["SCHEDULED", "ACTIVE", "PAUSED", "COMPLETED", "CANCELLED"]
ControlMode = Literal["AI_ACTIVE", "INSTRUCTOR_ACTIVE"]
ActivityStatus = Literal["OPEN", "CLOSED", "REVEALED"]
RecStatus = Literal["PROPOSED", "ACCEPTED", "REJECTED", "STALE"]
PlanStatus = Literal["DRAFT", "APPROVED", "PUBLISHED", "SUPERSEDED"]
PatchStatus = Literal["PROPOSED", "APPLIED", "REJECTED", "SUPERSEDED"]
WspecLifecycle = Literal["VALIDATED", "SHOWN", "PROMOTION_CANDIDATE", "PROMOTED_TO_TEMPLATE", "REJECTED"]


class SessionItem(LiveSession, ctx="live", item_type="SESSION"):
    status: SessionStatus
    control_mode: ControlMode
    topics: list[dict[str, Any]] | None = None
    stage_activity: dict[str, Any] | None = None
    version: StrictInt = Field(ge=1)
    started_at: UtcDateTime | None = None
    topic_started_at: UtcDateTime | None = None
    controller: StrictStr | None = None
    paused_at: UtcDateTime | None = None
    cancelled_at: UtcDateTime | None = None
    archived_at: UtcDateTime | None = None
    plan_id: UUID | None = None
    plan_version: StrictInt | None = None
    source_created_by: StrictStr | None = None


class SeqItem(LiveSeq, ctx="live", item_type="SEQ"):
    """The per-session event counter: every command moves it with a compare-and-set, so commit order == sequence order."""

    contiguous: StrictBool | None = None
    event_count: StrictInt | None = None
    source_last_sequence: StrictInt | None = None


class JoincodeItem(LiveJoincode, ctx="live", item_type="JOINCODE"):
    """UNIQUE(join_code) sentinel."""


class StaffItem(LiveStaff, ctx="live", item_type="STAFF"):
    role: Literal["OWNER", "CO_INSTRUCTOR"]


class PartItem(LivePart, ctx="live", item_type="PART"):
    role: Literal["INSTRUCTOR", "STUDENT", "OBSERVER"]
    group_id: StrictStr | None = None
    removed_at: UtcDateTime | None = None


class CmdItem(LiveCmd, ctx="live", item_type="CMD"):
    """Command receipt, keyed by the authenticated actor. ``request_hash`` is absent on migrated (legacy) receipts."""

    status: Literal["ACCEPTED", "REJECTED"]
    result: dict[str, Any] | None = None
    legacy_receipt: StrictBool | None = None
    request_hash: StrictStr | None = None
    source_actor_id: StrictStr | None = None


class TopicrunItem(LiveTopicrun, ctx="live", item_type="TOPICRUN"):
    status: Literal["PENDING", "ACTIVE", "DONE", "SKIPPED"]


class RecItem(DdbItem, ctx="live", item_type="REC"):
    """AI / policy / instructor-NL recommendation. ``(status == PROPOSED) == (decided_at is absent)``."""

    type: Literal["REC"] = "REC"
    PK: str = Field(pattern=_SESSION_PK)
    SK: str = Field(pattern=f"^REC#{_UUID}$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"action", "rationale"})
    live_session_id: UUID
    recommendation_id: UUID
    source: StrictStr
    action: dict[str, Any] | None = None
    rationale: StrictStr | None = None
    based_on_version: StrictInt
    status: RecStatus
    created_at: UtcDateTime
    version: StrictInt = Field(ge=1)
    attempt_count: StrictInt = Field(default=0, ge=0)
    last_error: StrictStr | None = None
    decided_by: StrictStr | None = None
    decided_at: UtcDateTime | None = None
    action_ref: S3Ref | None = None
    rationale_ref: S3Ref | None = None


class TakeoverItem(DdbItem, ctx="live", item_type="TAKEOVER"):
    type: Literal["TAKEOVER"] = "TAKEOVER"
    PK: str = Field(pattern=_SESSION_PK)
    SK: str = Field(pattern=f"^TAKEOVER#{_UUID}$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"handoff_packet"})
    live_session_id: UUID
    takeover_id: UUID
    scope: Literal["SESSION", "STUDENT", "GROUP"]
    scope_id: StrictStr
    instructor: StrictStr
    started_at: UtcDateTime
    version: StrictInt = Field(ge=1)
    handoff_packet: dict[str, Any] | None = None
    ended_at: UtcDateTime | None = None
    handoff_packet_ref: S3Ref | None = None


class TakeoverActiveItem(DdbItem, ctx="live", item_type="TAKEOVER_ACTIVE"):
    """Partial-UNIQUE sentinel: at most one open takeover per (scope, scope_id)."""

    type: Literal["TAKEOVER_ACTIVE"] = "TAKEOVER_ACTIVE"
    PK: str = Field(pattern=_SESSION_PK)
    SK: str = Field(pattern="^TAKEOVER_ACTIVE#(SESSION|STUDENT|GROUP)#.+$")
    live_session_id: UUID
    takeover_id: UUID
    scope: StrictStr
    scope_id: StrictStr
    started_at: UtcDateTime


class ActItem(LiveAct, ctx="live", item_type="ACT"):
    """One run of an activity in a session. ``answer_key`` is the server-only policy snapshot taken at open."""

    public: dict[str, Any] | None = None
    answer_key: dict[str, Any] | None = None
    status: ActivityStatus
    definition_status: StrictStr | None = None
    estimated_seconds: StrictInt | None = None
    closes_at: UtcDateTime | None = None
    definition_sha256: StrictStr | None = None


class RespItem(LiveResp, ctx="live", item_type="RESP"):
    response: dict[str, Any] | None = None
    is_correct: StrictBool | None = None
    confidence: StrictInt | None = None
    source_participant_id: StrictStr | None = None


class RespHistItem(DdbItem, ctx="live", item_type="RESPHIST"):
    """A superseded answer, append-only."""

    type: Literal["RESPHIST"] = "RESPHIST"
    PK: str = Field(pattern=_SESSION_PK)
    SK: str = Field(pattern=f"^ACT#{_UUID}#RHIST#[^#]+#\\d{{4}}$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"response"})
    live_session_id: UUID
    activity_instance_id: UUID
    participant_id: StrictStr
    attempt_no: StrictInt
    submitted_at: UtcDateTime
    superseded_at: UtcDateTime
    response: dict[str, Any] | None = None
    is_correct: StrictBool | None = None
    confidence: StrictInt | None = None
    client_command_id: StrictStr | None = None
    response_ref: S3Ref | None = None


class ActdefItem(DdbItem, ctx="live", item_type="ACTDEF"):
    """Inline (session-scoped) activity definition minted by a live path. STATIC definitions are never created here."""

    type: Literal["ACTDEF"] = "ACTDEF"
    PK: str = Field(pattern=f"^ACTDEF#{_UUID}$")
    SK: Literal["META"] = "META"
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"prompt", "options", "correctness_policy"})
    activity_id: UUID
    activity_type: StrictStr
    prompt: StrictStr | None = None
    options: list[Any] | None = None
    correctness_policy: dict[str, Any] | None = None
    estimated_seconds: StrictInt
    source_type: Literal["INSTRUCTOR_CREATED", "LIVE_AGENT_CREATED"]
    persistence_mode: Literal["SESSION", "EPHEMERAL"]
    created_by: StrictStr
    created_at: UtcDateTime
    version: StrictInt = Field(ge=1)
    live_session_id: UUID | None = None
    target_skill: StrictStr | None = None
    source_lineage: dict[str, Any] | None = None
    prompt_ref: S3Ref | None = None
    options_ref: S3Ref | None = None
    correctness_policy_ref: S3Ref | None = None


class WidgetItem(LiveWidget, ctx="live", item_type="WIDGET"):
    """Authoritative stage widget state (replaces ``session.stage.widgets``)."""

    spec: dict[str, Any] | None = None
    state: dict[str, Any] | None = None
    spec_source: StrictStr | None = None
    version: StrictInt = Field(ge=1)


class WspecItem(LiveWspec, ctx="live", item_type="WSPEC"):
    """Runtime / scratch widget spec. Library specs (STATIC, PROMOTED_TO_TEMPLATE) stay in PostgreSQL and mb-content."""

    lifecycle: WspecLifecycle
    persistence: Literal["STATIC", "SESSION", "EPHEMERAL"]
    spec: dict[str, Any] | None = None
    source_lineage: dict[str, Any] | None = None
    validation: dict[str, Any] | None = None
    live_session_id: UUID | None = None
    version: StrictInt = Field(ge=1)
    reviewed_by: StrictStr | None = None
    reviewed_at: UtcDateTime | None = None
    expires_at: UtcDateTime | None = None
    source_lifecycle: StrictStr | None = None
    library_ref: StrictStr | None = None


class PlanItem(DdbItem, ctx="live", item_type="PLAN"):
    type: Literal["PLAN"] = "PLAN"
    PK: str = Field(pattern=f"^PLAN#{_UUID}$")
    SK: Literal["META"] = "META"
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"topics"})
    plan_id: UUID
    plan_key: StrictStr
    version: StrictInt = Field(ge=1)
    title: StrictStr
    status: PlanStatus
    course_limit_seconds: StrictInt = Field(gt=0)
    interaction_buffer_seconds: StrictInt = Field(ge=0)
    hard_limit: StrictBool
    revision: StrictInt = Field(ge=1)
    session_count: StrictInt = Field(ge=0)
    created_by: StrictStr
    created_at: UtcDateTime
    updated_at: UtcDateTime
    topics: list[dict[str, Any]] | None = None
    parent_plan_id: UUID | None = None
    description: StrictStr | None = None
    approved_by: StrictStr | None = None
    approved_at: UtcDateTime | None = None
    published_by: StrictStr | None = None
    published_at: UtcDateTime | None = None
    topics_ref: S3Ref | None = None


class PlankeyCounterItem(DdbItem, ctx="live", item_type="PLANKEY_COUNTER"):
    """UNIQUE(plan_key, version): the highest version number ever issued for the key."""

    type: Literal["PLANKEY_COUNTER"] = "PLANKEY_COUNTER"
    PK: str = Field(pattern="^PLANKEY#.+$")
    SK: Literal["COUNTER"] = "COUNTER"
    plan_key: StrictStr
    max_version: StrictInt = Field(ge=1)


class PlankeyPublishedItem(DdbItem, ctx="live", item_type="PLANKEY_PUBLISHED"):
    """At most one published version per plan key."""

    type: Literal["PLANKEY_PUBLISHED"] = "PLANKEY_PUBLISHED"
    PK: str = Field(pattern="^PLANKEY#.+$")
    SK: Literal["PUBLISHED"] = "PUBLISHED"
    plan_key: StrictStr
    plan_id: UUID
    version: StrictInt = Field(ge=1)


class PlankeyEditableItem(DdbItem, ctx="live", item_type="PLANKEY_EDITABLE"):
    """At most one DRAFT/APPROVED version per plan key."""

    type: Literal["PLANKEY_EDITABLE"] = "PLANKEY_EDITABLE"
    PK: str = Field(pattern="^PLANKEY#.+$")
    SK: Literal["EDITABLE"] = "EDITABLE"
    plan_key: StrictStr
    plan_id: UUID
    version: StrictInt = Field(ge=1)


class ChatItem(DdbItem, ctx="live", item_type="CHAT"):
    type: Literal["CHAT"] = "CHAT"
    PK: str = Field(pattern=f"^CHAT#{_UUID}$")
    SK: Literal["META"] = "META"
    chat_session_id: UUID
    plan_id: UUID
    actor: StrictStr
    last_message_seq: StrictInt = Field(ge=0)
    created_at: UtcDateTime
    version: StrictInt = Field(ge=1)


class MsgItem(DdbItem, ctx="live", item_type="MSG"):
    type: Literal["MSG"] = "MSG"
    PK: str = Field(pattern=f"^CHAT#{_UUID}$")
    SK: str = Field(pattern=r"^MSG#\d{12}$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"content"})
    chat_session_id: UUID
    message_id: StrictInt = Field(ge=1)
    role: Literal["ADMIN", "ASSISTANT", "SYSTEM"]
    created_at: UtcDateTime
    content: StrictStr | None = None
    patch_id: UUID | None = None
    source_message_id: StrictInt | None = None
    content_ref: S3Ref | None = None


class PatchItem(DdbItem, ctx="live", item_type="PATCH"):
    type: Literal["PATCH"] = "PATCH"
    PK: str = Field(pattern=f"^CHAT#{_UUID}$")
    SK: str = Field(pattern=f"^PATCH#{_UUID}$")
    OFFLOADED: ClassVar[frozenset[str]] = frozenset({"operations", "impact", "validation"})
    chat_session_id: UUID
    patch_id: UUID
    plan_id: UUID
    plan_revision: StrictInt = Field(ge=1)
    summary: StrictStr
    proposer: Literal["DETERMINISTIC_PARSER", "LLM_PARSER", "DETERMINISTIC_ALTERNATIVE"]
    status: PatchStatus
    created_at: UtcDateTime
    version: StrictInt = Field(ge=1)
    operations: list[dict[str, Any]] | None = None
    impact: dict[str, Any] | None = None
    validation: dict[str, Any] | None = None
    result_plan_id: UUID | None = None
    decided_by: StrictStr | None = None
    decided_at: UtcDateTime | None = None
    operations_ref: S3Ref | None = None
    impact_ref: S3Ref | None = None
    validation_ref: S3Ref | None = None


ITEM_MODELS = [
    ActItem, ActdefItem, ChatItem, CmdItem, JoincodeItem, MsgItem, PartItem, PatchItem, PlanItem, PlankeyCounterItem,
    PlankeyEditableItem, PlankeyPublishedItem, RecItem, RespHistItem, RespItem, SeqItem, SessionItem, StaffItem,
    TakeoverActiveItem, TakeoverItem, TopicrunItem, WidgetItem, WspecItem,
]
LiveRuntimeItem = Annotated[
    ActItem | ActdefItem | ChatItem | CmdItem | JoincodeItem | MsgItem | PartItem | PatchItem | PlanItem
    | PlankeyCounterItem | PlankeyEditableItem | PlankeyPublishedItem | RecItem | RespHistItem | RespItem | SeqItem
    | SessionItem | StaffItem | TakeoverActiveItem | TakeoverItem | TopicrunItem | WidgetItem | WspecItem,
    Field(discriminator="type"),
]
