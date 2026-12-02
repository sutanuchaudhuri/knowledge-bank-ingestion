"""WP9 gate (requirement 71): the Socratic Studio and the agent-session routes answer a real journey with ZERO PostgreSQL access.

Two apps, both with every SQLAlchemy engine reachable from ``mathbank_rest`` replaced by the runtime guard (any use raises), and the
``socratic``, ``audit``, ``agent_sessions`` (plus ``learner`` and ``content``) stores on DynamoDB (moto):

* the Studio app (``socratic_app``) with real staff authentication in loopback ``local`` mode (cookie + CSRF + capability): health,
  strategies, resources, create / save / rename / validate / archive a draft, a preview from start to completion, revision and
  preview history, strategy review, and the audit trail the runtime wrote in the same transactions;
* the runtime profile alone, serving the agent-session routes: a student links their ADK conversation, lists and reads it, another
  student is refused, the admin reads the transcript and the unlinked count.

A route that still reaches SQL surfaces as a 500 and fails the journey; a negative control proves the guard bites.
"""
from __future__ import annotations

import sys
import uuid

import bcrypt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.engine import Engine
from test_wp9_socratic import (
    ACT_ID,
    ANSWER_KEY_SENTINEL,
    CODE,
    ROUTE_ID,
    seed_content,
    seed_strategies,
    sourced_program,
)
from wp9_support import TABLES, all_items, create_table

from mathbank_rest import profiles, socratic_app, socratic_service, stores
from mathbank_rest import socratic_local_auth as local
from mathbank_rest.config import settings
from mathbank_rest.db.postgres import RuntimeProfileHasNoPostgres
from mathbank_rest.stores import ddb
from mathbank_rest.stores.agent_sessions import DynamoDBAgentSessionsStore

ORIGIN = "http://127.0.0.1:5186"
PASSWORD = "synthetic-gate-password"
HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
APP = "mathbank_tutor"
ADMIN = {"X-Admin-Api-Key": "gate-key"}
BASE = "/v1/admin/socratic"


@pytest.fixture()
def world(content_table, monkeypatch):
    for ctx in TABLES:
        create_table(content_table, ctx)
    stores.reset_for_tests()
    for key, value in {
        "socratic_store": "dynamodb", "audit_store": "dynamodb", "agent_sessions_store": "dynamodb", "learner_store": "dynamodb",
        "content_store": "dynamodb", "admin_api_key": "gate-key", "socratic_access_audit": True,
        "socratic_auth_mode": "local", "socratic_local_username": "gate-author", "socratic_local_password_hash": SecretStr(HASH),
        "socratic_local_capabilities": ["author", "review_pedagogy", "manage_users"],
        "socratic_csrf_secret": SecretStr("offline-gate-csrf-secret-32-characters!!"), "socratic_allowed_origins": [ORIGIN],
        "socratic_cookie_secure": False, "socratic_session_seconds": 600, "cognito_user_pool_id": "", "cognito_client_id": "",
        "cognito_client_secret": SecretStr(""),
    }.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(local, "store", local.LocalSessionStore())
    seed_strategies()
    seed_content()
    ddb.put_item("agent_sessions", {"PK": "META#SCHEMA", "SK": "META", "type": "META", "schema": "dynamodb-v1", "adk_version": "2.11.0",
                                    "pg_schema_version": "1"})
    guard, replaced = RuntimeProfileHasNoPostgres(), 0
    for name, mod in list(sys.modules.items()):
        if name.startswith("mathbank_rest") and isinstance(getattr(mod, "engine", None), Engine):
            monkeypatch.setattr(mod, "engine", guard)
            replaced += 1
    assert replaced >= 3 and socratic_service.engine is guard, "the guard replaced too few engines; the gate would prove nothing"
    return content_table


@pytest.fixture()
def studio(world):
    with TestClient(socratic_app.app, base_url=ORIGIN, client=("127.0.0.1", 43210), raise_server_exceptions=False) as client:
        yield client


@pytest.fixture()
def runtime(world):
    with TestClient(profiles.create_app("runtime"), raise_server_exceptions=False) as client:
        yield client


def ok(r, status=200):
    assert r.status_code == status, f"{r.request.method} {r.request.url.path}: {r.status_code} {r.text[:400]}"
    return r.json()


def sign_in(c: TestClient) -> dict:
    session = ok(c.post(f"{BASE}/session", headers={"Origin": ORIGIN}, json={"username": "gate-author", "password": PASSWORD}))
    return {"Origin": ORIGIN, "X-CSRF-Token": session["csrf_token"]}


def write(headers: dict) -> dict:
    return {**headers, "Idempotency-Key": "k" + uuid.uuid4().hex[:16]}


# ------------------------------------------------------------------------------------------------- the Studio

def test_a_studio_journey_runs_without_postgres(studio):
    c = studio
    assert c.get(f"{BASE}/strategies").status_code == 401                     # no cookie, no data
    assert ok(c.get("/health"))["ok"] is True
    h = sign_in(c)
    assert ok(c.get(f"{BASE}/session"))["actor"]["actor_id"].startswith("local:")
    assert c.post(f"{BASE}/workflows", headers={"Idempotency-Key": "x", "Origin": ORIGIN}, json={"title": "t", "domain": "Algebra"}
                  ).status_code == 403                                         # CSRF still enforced

    assert [s["code"] for s in ok(c.get(f"{BASE}/strategies"))["strategies"]] == ["ALG_ISOLATE", "ALG_PATTERN", "GEO_CONSTRUCT"]
    found = ok(c.get(f"{BASE}/resources", params={"q": CODE}))["resources"]
    assert found[0]["canonical_code"] == CODE and found[0]["routes"][0]["route_release_id"] == ROUTE_ID

    # drafts
    created = ok(c.post(f"{BASE}/workflows", headers=write(h), json={"title": "Gate draft", "domain": "Algebra"}), 201)
    wid = created["workflow_id"]
    key = write(h)
    saved = ok(c.put(f"{BASE}/workflows/{wid}", headers=key, json={"expected_hash": created["content_hash"],
                                                                    "program": sourced_program().model_dump(mode="json")}))
    assert saved["revision"] == 2
    assert ok(c.put(f"{BASE}/workflows/{wid}", headers=key, json={"expected_hash": created["content_hash"],
                                                                  "program": sourced_program().model_dump(mode="json")}))["revision"] == 2  # replay
    stale = c.put(f"{BASE}/workflows/{wid}", headers=write(h), json={"expected_hash": created["content_hash"],
                                                                      "program": sourced_program().model_dump(mode="json")})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "SOCRATIC_DRAFT_STALE"
    renamed = ok(c.patch(f"{BASE}/workflows/{wid}", headers=write(h), json={"expected_hash": saved["content_hash"], "title": "Renamed"}))
    assert renamed["title"] == "Renamed" and renamed["revision"] == 3
    assert ok(c.post(f"{BASE}/workflows/{wid}/validate", headers=h, json={"expected_hash": renamed["content_hash"]}))["valid"] is True
    assert [r["revision"] for r in ok(c.get(f"{BASE}/workflows/{wid}/revisions"))["revisions"]] == [3, 2, 1]
    assert ok(c.get(f"{BASE}/workflows/{wid}/revisions/2"))["content_hash"] == saved["content_hash"]
    assert [w["title"] for w in ok(c.get(f"{BASE}/workflows"))["workflows"]] == ["Renamed"]

    # a preview from start to completion
    preview = ok(c.post(f"{BASE}/workflows/{wid}/simulate", headers=h, json={"expected_hash": renamed["content_hash"],
                                                                              "start_node_key": "quiz"}), 201)
    pid = preview["preview_id"]
    assert preview["activity"]["activity_id"] == ACT_ID and ANSWER_KEY_SENTINEL not in str(preview)
    answer = {"expected_version": 1, "idempotency_key": "r1", "current_node_key": "quiz", "activity_id": ACT_ID,
              "activity_revision": preview["activity"]["revision"], "response": {"selected_keys": ["0"]}}
    done = ok(c.post(f"{BASE}/previews/{pid}/respond", headers=h, json=answer))
    assert done["status"] == "COMPLETE" and done["current_node"]["key"] == "complete"
    assert ok(c.post(f"{BASE}/previews/{pid}/respond", headers=h, json=answer)) == done          # same key: replay
    assert ok(c.get(f"{BASE}/previews/{pid}"))["state_version"] == 2
    again = ok(c.post(f"{BASE}/workflows/{wid}/simulate", headers=h, json={"expected_hash": renamed["content_hash"],
                                                                           "start_node_key": "quiz"}), 201)
    ok(c.post(f"{BASE}/previews/{again['preview_id']}/assist", headers=h, json={"expected_version": 1, "idempotency_key": "a1"}))
    closed = ok(c.post(f"{BASE}/previews/{again['preview_id']}/close", headers=h, json={"expected_version": 2, "idempotency_key": "c1"}))
    assert closed["status"] == "COMPLETE"
    assert len(ok(c.get(f"{BASE}/workflows/{wid}/previews"))["previews"]) == 2

    # archive and back
    archived = ok(c.post(f"{BASE}/workflows/{wid}/archive", headers=write(h), json={"expected_hash": renamed["content_hash"]}))
    assert archived["workflow_id"] == wid and ok(c.get(f"{BASE}/workflows"))["workflows"] == []
    assert len(ok(c.get(f"{BASE}/workflows", params={"archived": "true"}))["workflows"]) == 1
    ok(c.post(f"{BASE}/workflows/{wid}/reactivate", headers=write(h), json={"expected_hash": renamed["content_hash"]}))

    # strategy review
    review = ok(c.post(f"{BASE}/strategies/ALG_PATTERN/reviews", headers=write(h), json={"decision": "APPROVED", "notes": "ok"}), 201)
    assert ok(c.get(f"{BASE}/strategies/ALG_PATTERN/reviews"))["latest_decision"] == "APPROVED" and review["decision"] == "APPROVED"

    # the audit trail written in the same transactions, readable by the user-admin capability only
    trail = ok(c.get(f"{BASE}/audit", params={"entity_type": "SOCRATIC_WORKFLOW", "entity_id": wid}))["records"]
    assert {r["action"] for r in trail} >= {"SOCRATIC_DRAFT_SAVED", "SOCRATIC_DRAFT_RENAMED", "SOCRATIC_PREVIEW_STARTED",
                                            "SOCRATIC_PREVIEW_CLOSED", "SOCRATIC_DRAFT_ARCHIVED", "SOCRATIC_DRAFT_REACTIVATED"}
    assert all(r["actor_id"].startswith("local:") for r in trail)
    access = ok(c.get(f"{BASE}/audit", params={"entity_type": "STAFF_USER", "entity_id": "gate-author"}))["records"]
    assert "STUDIO_SIGN_IN_SUCCEEDED" in {r["action"] for r in access}                           # the access audit uses mb-audit too
    assert c.get(f"{BASE}/audit", params={"entity_type": "STUDENT", "entity_id": "x"}).status_code == 422
    assert not [i for i in all_items("socratic") if i["type"] == "PREVIEW" and ANSWER_KEY_SENTINEL in str(i.get("activity_snapshot_ref"))]


def test_the_guard_bites_when_the_studio_store_is_postgres(studio, monkeypatch):
    """Negative control: on the Postgres store the same route reaches SQL, hits the guard and fails."""
    sign_in(studio)
    monkeypatch.setattr(settings, "socratic_store", "postgres")
    assert studio.get(f"{BASE}/strategies").status_code >= 500


# ------------------------------------------------------------------------------------------------- agent sessions

def register(c: TestClient, email: str) -> tuple[str, dict]:
    body = ok(c.post("/v1/learner/register", json={"email": email, "password": "correct horse 1", "first_name": "Ada", "last_name": "L"}), 201)
    return body["student_id"], {"Authorization": f"Bearer {body['access_token']}"}


def adk_conversation(user: str, session_id: str, *texts: str) -> None:
    """What the agent's DynamoDBSessionService writes (through the same REST store)."""
    store = DynamoDBAgentSessionsStore()
    store.create_session(APP, user, session_id, state={}, app_delta={}, user_delta={}, now=1_780_000_000.0)
    marker = "v1"
    for i, text in enumerate(texts):
        author = "user" if i % 2 == 0 else APP
        event = {"id": str(uuid.uuid4()), "invocation_id": f"inv-{i}", "author": author, "timestamp": 1_780_000_001.0 + i,
                 "content": {"role": "user" if author == "user" else "model", "parts": [{"text": text}]}}
        marker = store.append_event(APP, user, session_id, event=event, expected_marker=marker, last_update_time=1_780_000_000.0 + i,
                                    last_event_id=None, session_delta={}, app_delta={}, user_delta={})["marker"]


def test_the_agent_session_routes_run_without_postgres(runtime):
    c = runtime
    sid, auth = register(c, "ada@example.org")
    other_sid, other = register(c, "grace@example.org")
    adk_conversation(sid, "chat-1", "How do I factor x^2 - 1?", "Think of a difference of squares.")
    adk_conversation("anonymous", "chat-anon", "hello?")

    # linking: only the student's own ADK session, idempotent, and the SESSION item carries the link
    assert c.post("/v1/learner/agent-sessions", headers=auth, json={"agent_session_id": "nope"}).status_code == 404
    linked = ok(c.post("/v1/learner/agent-sessions", headers=auth, json={"agent_session_id": "chat-1", "surface": "SOLVE_WORKSPACE",
                                                                         "context": {"problem_code": CODE}}))
    assert linked["created"] is True
    assert ok(c.post("/v1/learner/agent-sessions", headers=auth, json={"agent_session_id": "chat-1"}))["created"] is False
    stamped = next(i for i in all_items("agent_sessions") if i["type"] == "SESSION" and i["session_id"] == "chat-1")
    assert stamped["linked_student_id"] == sid and stamped["update_marker"] == "v3"
    assert c.post("/v1/learner/agent-sessions", headers=other, json={"agent_session_id": "chat-1"}).status_code == 404   # not their session

    # what the student sees
    mine = ok(c.get("/v1/learner/agent-sessions", headers=auth))
    assert [m["agent_session_id"] for m in mine] == ["chat-1"] and mine[0]["event_count"] == 2
    assert mine[0]["preview"].startswith("How do I factor") and mine[0]["session_missing"] is False
    assert ok(c.get("/v1/learner/agent-sessions/chat-1", headers=auth))["agent_session_id"] == "chat-1"
    transcript = ok(c.get("/v1/learner/agent-sessions/chat-1/transcript", headers=auth))
    assert len(transcript["messages"]) == 2
    assert transcript["messages"][0]["text"].startswith("How do I factor") and transcript["student_id"] == sid

    # isolation
    assert c.get("/v1/learner/agent-sessions/chat-1/transcript", headers=other).status_code == 404
    assert ok(c.get("/v1/learner/agent-sessions", headers=other)) == []
    assert c.get("/v1/learner/agent-sessions/chat-1", headers=other).status_code == 404

    # the admin: every link, the unlinked count and the full transcript (also of an unlinked session)
    assert c.get("/v1/admin/agent-sessions").status_code in (401, 403)
    listing = ok(c.get("/v1/admin/agent-sessions", headers=ADMIN))
    assert [r["agent_session_id"] for r in listing["linked"]] == ["chat-1"] and listing["unlinked_count"] == 1
    full = ok(c.get("/v1/admin/agent-sessions/chat-anon/transcript", headers=ADMIN))
    assert full["linked"] is False and full["agent_user_id"] == "anonymous" and full["messages"][0]["text"] == "hello?"

    # unlink removes the link only; the conversation stays for the admin
    assert c.delete("/v1/learner/agent-sessions/chat-1", headers=auth).status_code == 204
    assert ok(c.get("/v1/learner/agent-sessions", headers=auth)) == []
    assert ok(c.get("/v1/admin/agent-sessions/chat-1/transcript", headers=ADMIN))["messages"]
    assert other_sid != sid


def test_the_agent_session_guard_bites_on_the_postgres_store(runtime, monkeypatch):
    _, auth = register(runtime, "ada@example.org")
    monkeypatch.setattr(settings, "agent_sessions_store", "postgres")
    assert runtime.get("/v1/learner/agent-sessions/chat-1/transcript", headers=auth).status_code >= 500


# ------------------------------------------------------------------------------------------------- audit reads

def test_the_audit_read_routes_run_without_postgres(runtime):
    from mathbank_rest.stores.audit import AuditEntry, DynamoDBAuditStore

    audit = DynamoDBAuditStore()
    entity = str(uuid.uuid4())
    ids = [audit.record_audit(AuditEntry("ADMIN", "staff:1", f"A{i}", "THEOREM", entity, after_state={"i": i}, request_id="req-1"))
           for i in range(3)]
    c = runtime
    assert c.get("/v1/admin/audit/action-logs", params={"entity_type": "theorem", "entity_id": entity}).status_code == 401
    page = ok(c.get("/v1/admin/audit/action-logs", headers=ADMIN, params={"entity_type": "theorem", "entity_id": entity, "limit": 2}))
    assert [r["audit_id"] for r in page["items"]] == ids[::-1][:2] and page["next_token"] and page["limit"] == 2
    rest = ok(c.get("/v1/admin/audit/action-logs", headers=ADMIN, params={"entity_type": "THEOREM", "entity_id": entity,
                                                                           "next_token": page["next_token"]}))
    assert [r["audit_id"] for r in rest["items"]] == [ids[0]] and rest["items"][0]["after_state"] == {"i": 0}
    by_request = ok(c.get("/v1/admin/audit/action-logs", headers=ADMIN, params={"request_id": "req-1", "action": "A1"}))
    assert [r["audit_id"] for r in by_request["items"]] == [ids[1]]
    assert c.get("/v1/admin/audit/action-logs", headers=ADMIN, params={"action": "A1"}).status_code == 422     # needs a partition
    assert ok(c.get(f"/v1/admin/audit/action-logs/{ids[2]}", headers=ADMIN))["action"] == "A2"
    assert c.get(f"/v1/admin/audit/action-logs/{uuid.uuid4()}", headers=ADMIN).status_code == 404
