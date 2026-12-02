"""Fluid widget + authoring REST (fluid widget pack 03/04/05/08/10/11/12/17/19/20).

* ``/v1/widgets/*`` — registry, validation, deterministic composition (FAST path), stored specs and the
  EPHEMERAL → PROMOTION_CANDIDATE → admin review → STATIC promotion lifecycle.
* ``/v1/tutor/format-math`` — LaTeX formatting for student input (deterministic, or agentic with a
  deterministic fallback). Available to students (JWT) and staff (admin key).
* ``/v1/authoring/*`` — presentation plans and the admin chat that proposes structured patches.

Persistence goes through ``stores.get_store("live")`` (``LIVE_STORE``: PostgreSQL today, ``mb-live`` on DynamoDB).
"""
from __future__ import annotations

from typing import Annotated, Literal

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from mathbank_rest import authoring, live_runtime, math_format, security, stores, widgets
from mathbank_rest.config import settings
from mathbank_rest.security import Actor

router = APIRouter(prefix="/v1", tags=["fluid-widgets"])
AdminActor = Annotated[Actor, Depends(security.require_admin_api_key)]
FORMATTER = math_format.openai_formatter  # injectable; tests replace it
PLAN_LLM_PARSER = None  # optional NL → patch fallback; deterministic parser is the default


def _run(fn, *args, **kwargs):
    """Call ``fn(live_store, *args)``; a domain rejection becomes the HTTP error with its ``{code, message, ...}`` detail."""
    try:
        return fn(stores.get_store("live"), *args, **kwargs)
    except (authoring.AuthoringError, live_runtime.LiveError) as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"code": exc.code, "message": str(exc), **exc.details}) from None


def staff_or_student(authorization: str | None = Header(default=None),
                     x_admin_api_key: str | None = Header(default=None)) -> dict:
    """Accept either the admin API key (staff) or a student bearer token."""
    if x_admin_api_key and x_admin_api_key == settings.admin_api_key:
        return {"role": "ADMIN", "student_id": None, "actor_id": security.SERVICE_ACTOR.id}
    if authorization and authorization.lower().startswith("bearer "):
        try:
            student_id = security.decode_access_token(authorization[7:].strip())
            security.assert_student_active(student_id)
            return {"role": "STUDENT", "student_id": str(student_id)}
        except (jwt.PyJWTError, ValueError, KeyError):
            pass
    raise HTTPException(status_code=401, detail="admin API key or student bearer token required")


# ------------------------------------------------------------------ widgets

class SpecBody(BaseModel):
    spec: dict
    audience: Literal["STUDENT", "INSTRUCTOR"] = "STUDENT"


class GenerateBody(BaseModel):
    intent: str = Field(min_length=1, max_length=1000)
    context: dict = Field(default_factory=dict)
    store: bool = False
    source_type: Literal["PRECOMPILED", "CORPUS_DERIVED", "LIVE_AGENT_CREATED", "INSTRUCTOR_CREATED"] = "LIVE_AGENT_CREATED"


class StoreBody(BaseModel):
    spec: dict
    source_type: Literal["PRECOMPILED", "CORPUS_DERIVED", "LIVE_AGENT_CREATED", "INSTRUCTOR_CREATED"] = "INSTRUCTOR_CREATED"
    live_session_id: str | None = None


class ReviewBody(BaseModel):
    decision: Literal["NOMINATE", "PROMOTE", "REJECT"]


@router.get("/widgets/registry")
def widget_registry() -> dict:
    return {"version": widgets.SPEC_VERSION, "widget_types": widgets.registry()}


@router.post("/widgets/validate")
def widget_validate(body: SpecBody, _: dict = Depends(staff_or_student)) -> dict:
    return _run(lambda st: st.get_widget_validation(body.spec, body.audience))


@router.post("/widgets/generate")
def widget_generate(body: GenerateBody, caller: dict = Depends(staff_or_student)) -> dict:
    """Deterministic FAST-path composition (never calls a model); optionally stores the result.

    Students (e.g. the tutor agent acting with the learner's token) may compose for display only;
    persisting a spec (``store``) stays staff-only."""
    if body.store and caller["role"] != "ADMIN":
        raise HTTPException(status_code=403, detail="storing widget specs requires the admin API key")
    composed = widgets.compose(body.intent, body.context)

    def go(st):
        check = st.get_widget_validation(composed["spec"])
        out = {**composed, "validation": {k: check[k] for k in ("valid", "errors", "warnings")}}
        if body.store and check["valid"]:
            out["stored"] = st.store_widget_spec(composed["spec"], body.source_type, caller["actor_id"])
        return out
    return _run(go)


@router.post("/widgets/specs", status_code=201)
def widget_store(body: StoreBody, actor: AdminActor) -> dict:
    return _run(lambda st: st.store_widget_spec(body.spec, body.source_type, actor.id, body.live_session_id))


@router.get("/widgets/specs")
def widget_specs(lifecycle: str | None = None, persistence: str | None = None, limit: int = Query(50, le=200),
                 _: None = Depends(security.require_admin_api_key)) -> dict:
    return {"items": _run(lambda st: st.list_widget_specs(lifecycle, persistence, limit))}


@router.get("/widgets/specs/{spec_id}")
def widget_spec(spec_id: str, caller: dict = Depends(staff_or_student)) -> dict:
    """Staff read any spec; a student only specs of a live session they joined (owner-scoped, WP1)."""
    return _run(lambda st: st.get_widget_spec(spec_id, caller["role"], caller["student_id"]))


@router.post("/widgets/specs/{spec_id}/review")
def widget_review(spec_id: str, body: ReviewBody, actor: AdminActor) -> dict:
    """Persistence promotion (fluid 19/20): agent-created → candidate → admin-approved STATIC template."""
    return _run(lambda st: st.review_widget_spec(spec_id, body.decision, actor.id))


# ------------------------------------------------------------------ LaTeX formatting for student input

class FormatBody(BaseModel):
    text: str = Field(min_length=1, max_length=math_format.MAX_CHARS)
    mode: Literal["deterministic", "agentic"] = "deterministic"


@router.post("/tutor/format-math")
def format_math(body: FormatBody, _: dict = Depends(staff_or_student)) -> dict:
    return math_format.format_math(body.text, body.mode, FORMATTER if body.mode == "agentic" else None)


# ------------------------------------------------------------------ authoring: presentation plans

class TopicIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    concept: str | None = None
    problem_ref: str | None = None
    planned_seconds: int = Field(gt=0)
    min_seconds: int | None = Field(default=None, gt=0)
    max_seconds: int | None = Field(default=None, gt=0)
    required: bool = True
    scenes: list[dict] = Field(default_factory=list)


class PlanPatchIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    course_limit_seconds: int | None = Field(default=None, gt=0)
    interaction_buffer_seconds: int | None = Field(default=None, ge=0)
    hard_limit: bool | None = None


class PlanIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = None
    plan_key: str | None = None
    course_limit_seconds: int = Field(gt=0)
    interaction_buffer_seconds: int = Field(0, ge=0)
    hard_limit: bool = False
    topics: list[TopicIn] = Field(default_factory=list)


class TopicsIn(BaseModel):
    topics: list[TopicIn]
    expected_revision: int | None = Field(default=None, ge=1)


class TimingIn(BaseModel):
    course_limit_seconds: int | None = Field(default=None, gt=0)
    interaction_buffer_seconds: int | None = Field(default=None, ge=0)
    hard_limit: bool | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class ChatIn(BaseModel):
    plan_id: str


class MessageIn(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class PatchDecision(BaseModel):
    action: Literal["APPLY", "MODIFY", "REJECT", "ASK_FOR_ALTERNATIVE"]
    operations: list[dict] | None = None


AdminOnly = Depends(security.require_admin_api_key)


@router.get("/authoring/presentation-plans", dependencies=[AdminOnly])
def plans(limit: int = Query(100, le=500), status: str | None = None, q: str | None = None, plan_key: str | None = None) -> dict:
    return {"items": _run(lambda st: st.list_plans(limit, status=status, q=q, plan_key=plan_key))}


@router.post("/authoring/presentation-plans", status_code=201, dependencies=[AdminOnly])
def create_plan(body: PlanIn, x_actor_id: str | None = Header(default=None)) -> dict:
    return _run(lambda st: st.create_plan(body.model_dump(), x_actor_id or "admin"))


@router.get("/authoring/presentation-plans/{plan_id}", dependencies=[AdminOnly])
def plan(plan_id: str) -> dict:
    return _run(lambda st: st.get_plan(plan_id))


@router.patch("/authoring/presentation-plans/{plan_id}", dependencies=[AdminOnly])
def plan_patch(plan_id: str, body: PlanPatchIn, expected_revision: int | None = Query(default=None, ge=1)) -> dict:
    return _run(lambda st: st.update_plan(plan_id, body.model_dump(exclude_none=True), expected_revision))


@router.delete("/authoring/presentation-plans/{plan_id}", dependencies=[AdminOnly])
def plan_delete(plan_id: str) -> dict:
    """Delete an unused draft (never approved, published or run live) together with its chats."""
    return _run(lambda st: st.delete_plan(plan_id))


@router.put("/authoring/presentation-plans/{plan_id}/topics", dependencies=[AdminOnly])
def plan_topics(plan_id: str, body: TopicsIn) -> dict:
    return _run(lambda st: st.update_plan_topics(plan_id, [t.model_dump() for t in body.topics], body.expected_revision))


@router.patch("/authoring/presentation-plans/{plan_id}/timing", dependencies=[AdminOnly])
def plan_timing(plan_id: str, body: TimingIn) -> dict:
    return _run(lambda st: st.update_plan_timing(plan_id, body.model_dump(exclude_none=True, exclude={"expected_revision"}),
                                                  body.expected_revision))


@router.post("/authoring/presentation-plans/{plan_id}/validate", dependencies=[AdminOnly])
def plan_validate(plan_id: str) -> dict:
    return _run(lambda st: authoring.validate_plan(st.get_plan(plan_id)))


@router.post("/authoring/presentation-plans/{plan_id}/approve", dependencies=[AdminOnly])
def plan_approve(plan_id: str, x_actor_id: str | None = Header(default=None)) -> dict:
    return _run(lambda st: st.approve_plan(plan_id, x_actor_id or "admin"))


@router.post("/authoring/presentation-plans/{plan_id}/publish", dependencies=[AdminOnly])
def plan_publish(plan_id: str, x_actor_id: str | None = Header(default=None)) -> dict:
    return _run(lambda st: st.publish_plan(plan_id, x_actor_id or "admin"))


@router.post("/authoring/presentation-plans/{plan_id}/new-version", status_code=201, dependencies=[AdminOnly])
def plan_new_version(plan_id: str, x_actor_id: str | None = Header(default=None)) -> dict:
    return _run(lambda st: st.new_plan_version(plan_id, x_actor_id or "admin"))


@router.get("/authoring/presentation-plans/{plan_id}/chat-sessions", dependencies=[AdminOnly])
def plan_chats(plan_id: str) -> dict:
    return {"items": _run(lambda st: st.list_plan_chats(plan_id))}


@router.get("/authoring/presentation-plans/{plan_id}/live-sessions", dependencies=[AdminOnly])
def plan_live_sessions(plan_id: str) -> dict:
    return {"items": _run(lambda st: st.list_plan_sessions(plan_id))}


@router.post("/authoring/chat/sessions", status_code=201, dependencies=[AdminOnly])
def chat_create(body: ChatIn, x_actor_id: str | None = Header(default=None)) -> dict:
    return _run(lambda st: st.create_chat(body.plan_id, x_actor_id or "admin"))


@router.get("/authoring/chat/sessions/{chat_id}", dependencies=[AdminOnly])
def chat_get(chat_id: str) -> dict:
    return _run(lambda st: st.get_chat(chat_id))


@router.get("/authoring/chat/sessions/{chat_id}/messages", dependencies=[AdminOnly])
def chat_messages(chat_id: str, after_id: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=200)) -> dict:
    return {"items": _run(lambda st: st.list_chat_messages(chat_id, after_id, limit))}


@router.post("/authoring/chat/sessions/{chat_id}/messages", dependencies=[AdminOnly])
def chat_message(chat_id: str, body: MessageIn) -> dict:
    return _run(lambda st: st.post_chat_message(chat_id, body.content, PLAN_LLM_PARSER))


@router.get("/authoring/chat/sessions/{chat_id}/proposed-patches", dependencies=[AdminOnly])
def chat_patches(chat_id: str) -> dict:
    return {"items": _run(lambda st: st.list_patches(chat_id))}


@router.post("/authoring/chat/sessions/{chat_id}/proposed-patches/{patch_id}/apply", dependencies=[AdminOnly])
def chat_patch_decide(chat_id: str, patch_id: str, body: PatchDecision,
                      x_actor_id: str | None = Header(default=None)) -> dict:
    return _run(lambda st: st.decide_patch(chat_id, patch_id, body.action, x_actor_id or "admin", body.operations))
