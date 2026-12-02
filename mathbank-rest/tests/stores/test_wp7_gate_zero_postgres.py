"""WP7 gate (requirement 71): the live classroom, activities, widgets and presentation plans answer a real class with ZERO PostgreSQL
access.

The runtime app is built from the runtime profile (``live`` and ``fluid`` are in ``RUNTIME_ROUTERS``); the ``live``, ``learner`` and
``content`` stores are ``dynamodb`` (moto), students authenticate with real JWTs, and every SQLAlchemy engine reachable from
``mathbank_rest`` is replaced by the runtime guard (any use raises). A route that still reaches SQL surfaces as a 500 and fails the
journey; a negative control proves the guard bites.

Journey: author a plan (edit, approve, chat patch, publish, new version, delete a draft) -> start a session from it -> two students
join -> the event cursor -> an inline poll answered and graded server-side with no key to the student -> close / reveal -> widgets ->
tutor proposals and auto-apply -> takeover / release -> groups, removal, cancel -> admin lists and audit -> owner scoping throughout.
"""
from __future__ import annotations

import json
import sys
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from wp7_support import live_table  # noqa: F401

from mathbank_rest import profiles, widgets
from mathbank_rest.config import settings
from mathbank_rest.db.postgres import RuntimeProfileHasNoPostgres
from mathbank_rest.routers import live as live_router

KEY = {"X-Admin-Api-Key": "gate-key"}
ALICE, BOB = {**KEY, "X-Actor-Id": "alice"}, {**KEY, "X-Actor-Id": "bob"}
SPEC = widgets.compose("power of a point")["spec"]
SECRETS = ("correct_option", "correctness_policy", "answer_key", "is_correct", "correct_rate")


@pytest.fixture()
def runtime(content_table, live_table, monkeypatch):
    for k, v in (("live_store", "dynamodb"), ("learner_store", "dynamodb"), ("content_store", "dynamodb"), ("admin_api_key", "gate-key")):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(live_router, "RESPONDER", lambda ctx, message: {"text": f"echo: {message}", "widget_intent": ""})
    app = profiles.create_app("runtime")                      # imports every runtime router (and so their ``engine`` names)
    guard, replaced = RuntimeProfileHasNoPostgres(), 0
    for name, mod in list(sys.modules.items()):
        if name.startswith("mathbank_rest") and isinstance(getattr(mod, "engine", None), Engine):
            monkeypatch.setattr(mod, "engine", guard)
            replaced += 1
    assert replaced >= 5, "the guard replaced too few engines; the gate would prove nothing"
    return TestClient(app, raise_server_exceptions=False)


def ok(r, status=200):
    assert r.status_code == status, f"{r.request.method} {r.request.url.path}: {r.status_code} {r.text[:400]}"
    return r.json()


def register(c, email):
    body = ok(c.post("/v1/learner/register", json={"email": email, "password": "correct horse 1", "first_name": email[:3], "last_name": "X"}), 201)
    return body["student_id"], {"Authorization": "Bearer " + body["access_token"]}


def test_a_whole_class_runs_without_postgres(runtime):
    c = runtime
    assert {"/v1/live/sessions", "/v1/authoring/presentation-plans", "/v1/widgets/specs", "/v1/live/sessions/{sid}/events"} <= set(
        c.get("/openapi.json").json()["paths"])

    # ---- presentation plan authoring
    plan = ok(c.post("/v1/authoring/presentation-plans", headers=ALICE, json={
        "title": "Power of a point", "course_limit_seconds": 1500,
        "topics": [{"title": "Secants", "planned_seconds": 600}, {"title": "Chords", "planned_seconds": 600, "required": False}]}), 201)
    pid = plan["plan_id"]
    assert plan["created_by"] == "alice" and plan["revision"] == 1
    edited = ok(c.patch(f"/v1/authoring/presentation-plans/{pid}", headers=ALICE, params={"expected_revision": 1}, json={"description": "d"}))
    assert edited["revision"] == 2
    stale = c.patch(f"/v1/authoring/presentation-plans/{pid}", headers=ALICE, params={"expected_revision": 1}, json={"description": "e"})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "REVISION_CONFLICT"
    chat = ok(c.post("/v1/authoring/chat/sessions", headers=ALICE, json={"plan_id": pid}), 201)
    cid = chat["chat_session_id"]
    posted = ok(c.post(f"/v1/authoring/chat/sessions/{cid}/messages", headers=ALICE, json={"content": "set topic 1 to 5 minutes"}))
    patch_id = posted["patches"][0]["patch_id"]
    applied = ok(c.post(f"/v1/authoring/chat/sessions/{cid}/proposed-patches/{patch_id}/apply", headers=ALICE, json={"action": "APPLY"}))
    assert applied["patches"][0]["status"] == "APPLIED"
    assert [m["message_id"] for m in ok(c.get(f"/v1/authoring/chat/sessions/{cid}/messages", headers=ALICE, params={"after_id": 2}))["items"]] == [3]
    assert [p["chat_session_id"] for p in ok(c.get(f"/v1/authoring/presentation-plans/{pid}/chat-sessions", headers=ALICE))["items"]] == [cid]
    assert ok(c.post(f"/v1/authoring/presentation-plans/{pid}/validate", headers=ALICE))["valid"] is True
    ok(c.post(f"/v1/authoring/presentation-plans/{pid}/approve", headers=ALICE))
    assert ok(c.post(f"/v1/authoring/presentation-plans/{pid}/publish", headers=ALICE))["status"] == "PUBLISHED"
    assert c.patch(f"/v1/authoring/presentation-plans/{pid}", headers=ALICE, json={"title": "x"}).status_code == 409
    v2 = ok(c.post(f"/v1/authoring/presentation-plans/{pid}/new-version", headers=ALICE), 201)
    assert v2["version"] == 2
    assert {p["status"] for p in ok(c.get("/v1/authoring/presentation-plans", headers=ALICE, params={"plan_key": plan["plan_key"]}))["items"]} == {"PUBLISHED", "DRAFT"}
    draft = ok(c.post("/v1/authoring/presentation-plans", headers=ALICE, json={"title": "Scratch", "course_limit_seconds": 600,
                                                                             "topics": [{"title": "t", "planned_seconds": 60}]}), 201)
    assert ok(c.delete(f"/v1/authoring/presentation-plans/{draft['plan_id']}", headers=ALICE))["deleted"] is True
    assert c.get(f"/v1/authoring/presentation-plans/{draft['plan_id']}", headers=ALICE).status_code == 404
    assert c.get("/v1/authoring/presentation-plans").status_code in (401, 403)

    # ---- a session from the published plan; owner scoping
    session = ok(c.post("/v1/live/sessions", headers=ALICE, json={"plan_id": pid}), 201)
    sid, code = session["session_id"], session["join_code"]
    assert session["title"] == "Power of a point" and len(session["topics"]) == 2
    assert [s["session_id"] for s in ok(c.get("/v1/live/sessions", headers=ALICE))["items"]] == [sid]
    assert ok(c.get("/v1/live/sessions", headers=BOB))["items"] == []
    assert sid in [s["session_id"] for s in ok(c.get("/v1/admin/live/sessions", headers=KEY))["items"]]
    assert [s["session_id"] for s in ok(c.get(f"/v1/authoring/presentation-plans/{pid}/live-sessions", headers=ALICE))["items"]] == [sid]
    denied = c.get(f"/v1/live/sessions/{sid}/state", headers=BOB)
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "NOT_SESSION_STAFF"
    assert c.post(f"/v1/live/sessions/{sid}/pause", headers=BOB, json={}).status_code == 403
    assert c.get(f"/v1/live/sessions/{sid}/state").status_code == 401

    # ---- students join
    ada, ada_auth = register(c, "ada@example.org")
    bea, bea_auth = register(c, "bea@example.org")
    joined = ok(c.post("/v1/live/sessions/join", headers=ada_auth, json={"join_code": code}))
    assert joined["participant_id"] == f"student:{ada}" and joined["display_name"] == "ada X"
    ok(c.post("/v1/live/sessions/join", headers=bea_auth, json={"join_code": code, "display_name": "Bea"}))
    assert c.post("/v1/live/sessions/join", headers=ALICE, json={"join_code": code}).status_code == 403
    assert c.post("/v1/live/sessions/join", headers=ada_auth, json={"join_code": "NOPE99"}).status_code == 404
    assert [s["session_id"] for s in ok(c.get("/v1/learner/live-sessions", headers=ada_auth))["items"]] == [sid]
    assert c.get("/v1/learner/live-sessions", headers=ALICE).status_code == 403

    # ---- start, cursor, snapshot
    version = ok(c.get(f"/v1/live/sessions/{sid}/state", headers=ALICE))["state_version"]
    started = ok(c.post(f"/v1/live/sessions/{sid}/transition", headers=ALICE, json={"to": "START", "expected_session_version": version}))
    assert started["event"]["event_type"] == "session.started"
    again = ok(c.post(f"/v1/live/sessions/{sid}/commands", headers=ALICE, json={"command_type": "PAUSE", "client_command_id": "pause-1"}))
    assert ok(c.post(f"/v1/live/sessions/{sid}/commands", headers=ALICE, json={"command_type": "PAUSE", "client_command_id": "pause-1"}))["duplicate"] is True
    assert again["status"] == "ACCEPTED"
    ok(c.post(f"/v1/live/sessions/{sid}/resume", headers=ALICE, json={}))
    page = ok(c.get(f"/v1/live/sessions/{sid}/events", headers=ALICE, params={"after_sequence": 0, "limit": 3}))
    assert [e["sequence"] for e in page["events"]] == [1, 2, 3] and page["next_after"] == 3
    rest = ok(c.get(f"/v1/live/sessions/{sid}/events", headers=ALICE, params={"after_sequence": page["next_after"]}))
    assert rest["events"][-1]["sequence"] == rest["last_sequence"]
    head = ok(c.get(f"/v1/realtime/sessions/{sid}", headers=ada_auth))
    assert head["last_sequence"] == rest["last_sequence"] and f"student:student:{ada}" in head["rooms"]
    assert ok(c.get(f"/v1/live/sessions/{sid}/time", headers=ALICE))["status"] in ("ON_TRACK", "BEHIND", "OVER")
    outsider, outsider_auth = register(c, "cy@example.org")
    assert c.get(f"/v1/live/sessions/{sid}/state", headers=outsider_auth).status_code == 403
    assert c.get(f"/v1/live/sessions/{sid}/events", headers=outsider_auth).status_code == 403

    # ---- an inline poll: graded on the server, never keyed to a student
    forged = c.post(f"/v1/live/sessions/{sid}/activities", headers=ALICE, json={"definition": {
        "activity_type": "LIVE_POLL", "prompt": "Which?", "options": [{"key": "A"}, {"key": "B"}], "source_type": "PRECOMPILED"}})
    assert forged.status_code == 422 and forged.json()["detail"]["code"] == "ACTIVITY_INVALID"       # no minting of precompiled content
    opened = ok(c.post(f"/v1/live/sessions/{sid}/activities", headers=ALICE, json={"definition": {
        "activity_type": "LIVE_POLL", "prompt": "Which?", "options": [{"key": "A", "label": "one"}, {"key": "B", "label": "two"}],
        "correctness_policy": {"correct_option": "B"}}}))
    aid = opened["event"]["payload"]["activity_instance_id"]
    assert ok(c.post(f"/v1/live/sessions/{sid}/activities/{aid}/responses", headers=ada_auth, json={"option": "B", "confidence": 3}))["status"] == "ACCEPTED"
    ok(c.post(f"/v1/live/sessions/{sid}/activities/{aid}/responses", headers=bea_auth, json={"option": "A"}))
    assert c.post(f"/v1/live/sessions/{sid}/activities/{aid}/responses", headers=outsider_auth, json={"option": "A"}).status_code == 403
    for auth in (ada_auth, bea_auth):
        seen = json.dumps([ok(c.get(f"/v1/live/sessions/{sid}/state", headers=auth)),
                           ok(c.get(f"/v1/live/sessions/{sid}/events", headers=auth, params={"limit": 1000}))])
        assert not [s for s in SECRETS if s in seen], seen[:300]
    early = c.get(f"/v1/live/sessions/{sid}/activities/{aid}/aggregate", headers=ada_auth)
    assert early.status_code == 403 and early.json()["detail"]["code"] == "NOT_REVEALED"
    assert c.get(f"/v1/live/sessions/{sid}/activities/{aid}/aggregate", headers=outsider_auth).status_code == 403
    agg = ok(c.get(f"/v1/live/sessions/{sid}/activities/{aid}/aggregate", headers=ALICE))
    assert agg["response_count"] == 2 and agg["correct_rate"] == 0.5 and agg["correct_option"] == "B"
    assert [r["status"] for r in ok(c.get(f"/v1/live/sessions/{sid}/activities", headers=ALICE))["items"]] == ["OPEN"]
    raw = ok(c.get(f"/v1/live/sessions/{sid}/activities/{aid}/responses", headers=ALICE))["items"]
    assert sorted(r["participant_id"] for r in raw) == ["anonymous-1", "anonymous-2"]
    assert ok(c.post(f"/v1/live/sessions/{sid}/activities/{aid}/close", headers=ALICE, json={}))["event"]["event_type"] == "activity.closed"
    assert c.post(f"/v1/live/sessions/{sid}/activities/{aid}/responses", headers=ada_auth, json={"option": "A"}).status_code == 409
    ok(c.post(f"/v1/live/sessions/{sid}/activities/{aid}/reveal", headers=ALICE, json={}))
    revealed = ok(c.get(f"/v1/live/sessions/{sid}/activities/{aid}/aggregate", headers=ada_auth))
    assert revealed["correct_option"] == "B" and revealed["status"] == "REVEALED"
    mine = ok(c.get("/v1/learner/live-activities", headers=ada_auth))["items"]
    assert mine[0]["activity_instance_id"] == aid and mine[0]["is_correct"] is True
    assert ok(c.get("/v1/learner/live-activities", headers=bea_auth))["items"][0]["is_correct"] is False
    definition = ok(c.post("/v1/activities/definitions", headers=ALICE, json={
        "activity_type": "LIVE_POLL", "prompt": "Q?", "options": [{"key": "A"}, {"key": "B"}], "source_type": "INSTRUCTOR_CREATED"}), 201)
    assert definition["activity_id"]
    assert c.post("/v1/activities/definitions", headers=ALICE, json={"prompt": "Q?", "persistence_mode": "STATIC"}).status_code == 422

    # ---- widgets: stage, state, owner-scoped specs, review
    shown = ok(c.post(f"/v1/live/sessions/{sid}/widgets", headers=ALICE, json={"spec": SPEC, "widget_instance_id": "w-1"}))
    spec_id = shown["event"]["payload"]["widget_spec_id"]
    ok(c.patch(f"/v1/live/sessions/{sid}/widgets/w-1/state", headers=ALICE, json={"operations": [{"op": "HIGHLIGHT", "targets": ["P"]}]}))
    assert "w-1" in [w["widget_instance_id"] for w in ok(c.get(f"/v1/live/sessions/{sid}/state", headers=ada_auth))["widgets"]]
    assert ok(c.get(f"/v1/widgets/specs/{spec_id}", headers=ada_auth))["widget_spec_id"] == spec_id
    assert "created_by" not in ok(c.get(f"/v1/widgets/specs/{spec_id}", headers=ada_auth))
    assert c.get(f"/v1/widgets/specs/{spec_id}", headers=outsider_auth).status_code == 403
    assert ok(c.get(f"/v1/widgets/specs/{spec_id}", headers=KEY))["created_by"] == "instructor:alice"
    listed = ok(c.get("/v1/widgets/specs", headers=KEY, params={"lifecycle": "SHOWN"}))["items"]
    assert spec_id in [s["widget_spec_id"] for s in listed] and {s["widget_type"] for s in listed} == {"GEOMETRY_DIAGRAM", "POLL_RESULT"}
    assert ok(c.post(f"/v1/widgets/specs/{spec_id}/review", headers=KEY, json={"decision": "NOMINATE"}))["lifecycle"] == "PROMOTION_CANDIDATE"
    assert ok(c.post("/v1/widgets/validate", headers=ada_auth, json={"spec": SPEC}))["valid"] is True
    ok(c.post("/v1/widgets/generate", headers=KEY, json={"intent": "power of a point", "store": True}))
    ok(c.delete(f"/v1/live/sessions/{sid}/widgets/w-1", headers=ALICE))

    # ---- tutor and recommendations
    context = ok(c.get(f"/v1/tutor/sessions/{sid}/context", headers=KEY, params={"participant_id": f"student:{ada}"}))
    assert context["ai_in_control"] is True and "answer_key" not in json.dumps(context)      # the reveal itself is public by design
    version = context["session"]["state_version"]
    auto = ok(c.post(f"/v1/tutor/sessions/{sid}/actions", headers=KEY, json={"action": {"command_type": "NEXT"}, "based_on_version": version}))
    assert auto["applied"] is True
    queued = ok(c.post(f"/v1/tutor/sessions/{sid}/actions", headers=KEY, json={
        "action": {"command_type": "LOCK_AGENT"}, "based_on_version": ok(c.get(f"/v1/live/sessions/{sid}/state", headers=ALICE))["state_version"]}))
    assert queued["status"] == "PROPOSED"
    said = ok(c.post(f"/v1/tutor/sessions/{sid}/messages", headers=KEY, json={"message": "why?", "participant_id": f"student:{ada}"}))
    assert said["delivered"] is True and said["reply"]["text"] == "echo: why?"
    props = ok(c.get(f"/v1/instructor/live/{sid}/recommendations", headers=ALICE, params={"status": "PROPOSED"}))["items"]
    assert {p["source"] for p in props} == {"AI_TUTOR", "POLL_BRANCH"} and queued["recommendation_id"] in [p["recommendation_id"] for p in props]
    assert c.get(f"/v1/instructor/live/{sid}/recommendations", headers=BOB).status_code == 403
    done = ok(c.post(f"/v1/instructor/live/{sid}/recommendations/{queued['recommendation_id']}", headers=ALICE, json={"decision": "ACCEPT"}))
    assert done["status"] == "ACCEPTED"
    nl = ok(c.post(f"/v1/instructor/live/{sid}/commands", headers=ALICE, json={"message": "unlock the agent", "auto_apply": True}))
    assert nl["actions"][0]["status"] == "ACCEPTED"

    # ---- override, takeover history, groups, removal, audit
    took = ok(c.post(f"/v1/instructor/live/{sid}/overrides", headers=ALICE, json={"action": "TAKEOVER", "scope": "SESSION"}))
    assert took["handoff_packet"]["scope"] == "SESSION"
    assert ok(c.get(f"/v1/instructor/live/{sid}/handoff", headers=ALICE))["scope"] == "SESSION"
    ok(c.post(f"/v1/instructor/live/{sid}/overrides", headers=ALICE, json={"action": "RELEASE", "scope": "SESSION"}))
    assert len(ok(c.get(f"/v1/live/sessions/{sid}/takeovers", headers=ALICE))["items"]) == 1
    ok(c.put(f"/v1/live/sessions/{sid}/participants/student:{bea}", headers=ALICE, json={"group_id": "g1"}))
    assert ok(c.get(f"/v1/live/sessions/{sid}/state", headers=bea_auth))["me"]["group_id"] == "g1"
    ok(c.put(f"/v1/live/sessions/{sid}/participants/student:{bea}", headers=ALICE, json={"removed": True}))
    assert c.get(f"/v1/live/sessions/{sid}/state", headers=bea_auth).status_code == 403
    rejected = c.post(f"/v1/live/sessions/{sid}/pause", headers=ALICE, json={"expected_session_version": 1})
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "STALE_VERSION"
    audit = ok(c.get(f"/v1/admin/live/sessions/{sid}/commands", headers=KEY, params={"status": "REJECTED"}))["items"]
    codes = [a["result"]["error"]["code"] for a in audit]            # newest first
    assert codes[0] == "STALE_VERSION" and {"NOT_SESSION_STAFF", "ACTIVITY_CLOSED"} <= set(codes)
    packet_free = ok(c.get(f"/v1/admin/live/sessions/{sid}/commands", headers=KEY))["items"]
    assert all("handoff_packet" not in a["result"] for a in packet_free)
    assert any("handoff_packet" in a["result"] for a in ok(c.get(f"/v1/admin/live/sessions/{sid}/commands", headers=KEY, params={"include": "packet"}))["items"])
    cancelled = ok(c.post(f"/v1/live/sessions/{sid}/cancel", headers=ALICE, json={}))
    assert cancelled["event"]["event_type"] == "session.cancelled"
    assert ok(c.get("/v1/admin/live/sessions", headers=KEY, params={"status": "CANCELLED"}))["items"][0]["session_id"] == sid
    assert uuid.UUID(sid)


def test_the_gate_would_catch_a_route_that_still_uses_sql(runtime, monkeypatch):
    """Negative control: with the live store on Postgres the same route reaches SQL and the guard turns it into a 500."""
    monkeypatch.setattr(settings, "live_store", "postgres")
    assert runtime.get("/v1/live/sessions", headers=ALICE).status_code in (500, 503)
