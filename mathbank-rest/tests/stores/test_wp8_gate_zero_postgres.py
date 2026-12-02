"""WP8 gate (requirement 71): attempt media, artifacts and geometry scenes answer a real learner/staff journey with ZERO PostgreSQL.

The runtime app is the runtime profile alone (``attempt_media``, ``artifacts``, ``geometry_scenes`` and ``geometry_interpretation`` are
in ``RUNTIME_ROUTERS``) plus the staff half of the artifacts router; ``media``, ``artifacts``, ``geometry``, ``learner`` and ``content``
stores are ``dynamodb`` (moto), vectors are the in-memory S3 Vectors stand-in, object bytes live in memory, real JWT authentication is
used, and every SQLAlchemy engine reachable from ``mathbank_rest`` (the Postgres stores included) is replaced by the runtime guard, so
a route that still reaches SQL turns into a 500. Model calls (transcription, alignment) are scripted.
"""
from __future__ import annotations

import math
import sys
import uuid

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from test_wp5_gate_zero_postgres import ok, register
from test_wp5_solve import CODE, seed_content

from mathbank_rest import artifact_runtime as ar
from mathbank_rest import profiles, stores
from mathbank_rest.attempt_media_models import Assessment, Step, Transcript
from mathbank_rest.config import settings
from mathbank_rest.db.postgres import RuntimeProfileHasNoPostgres
from mathbank_rest.routers import attempt_media as media_routes
from mathbank_rest.vector_catalog import DIMENSIONS
from mathbank_rest.vector_store import MemoryVectorStore, set_vector_store_for_tests

ADMIN = {"X-Admin-Api-Key": "gate-key"}
PROFILE = {"provider": "direct_openai", "model": "text-embedding-3-small", "dimensions": 1536}
SCENE = {"scene_id": "gate_scene", "objects": {"A": {"type": "POINT"}, "B": {"type": "POINT"}},
         "positions": {"A": [120, 120], "B": [380, 120]}}

pytest_plugins = ("wp8_support",)      # moto tables, in-memory objects and the `wp8` fixture


def png() -> bytes:
    return fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 16, 16), False).tobytes("png")


def vec(angle: float) -> list[float]:
    out = [0.0] * DIMENSIONS
    out[0], out[1] = math.cos(angle), math.sin(angle)
    return out


@pytest.fixture()
def runtime(wp8, monkeypatch):
    for k, v in (("media_store", "dynamodb"), ("artifacts_store", "dynamodb"), ("geometry_store", "dynamodb"),
                 ("learner_store", "dynamodb"), ("content_store", "dynamodb"), ("admin_api_key", "gate-key")):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(ar, "embedding_profile", lambda: dict(PROFILE))
    seed_content()
    set_vector_store_for_tests(MemoryVectorStore())
    # the Postgres stores are imported first so the guard replaces their engines as well
    import mathbank_rest.stores.artifacts.postgres
    import mathbank_rest.stores.media.postgres  # noqa: F401
    guard, replaced = RuntimeProfileHasNoPostgres(), 0
    for name, mod in list(sys.modules.items()):
        if name.startswith("mathbank_rest") and isinstance(getattr(mod, "engine", None), Engine):
            monkeypatch.setattr(mod, "engine", guard)
            replaced += 1
    assert replaced >= 5, "the guard replaced too few engines; the gate would prove nothing"
    yield TestClient(profiles.create_app("runtime", extra=("artifacts_admin",)), raise_server_exceptions=False)
    set_vector_store_for_tests(None)


def test_attempt_media_journey_runs_without_postgres(runtime, monkeypatch, wp8):
    c = runtime
    _, alice = register(c, "alice@example.org")
    _, bob = register(c, "bob@example.org")
    base = "/v1/attempt-media"

    assert c.post(f"{base}/submissions", json={"problem_ref": CODE}).status_code in (401, 403)      # no token, no data
    assert c.post(f"{base}/submissions", headers=ADMIN, json={"problem_ref": CODE}).status_code == 403   # students submit, staff do not
    assert c.post(f"{base}/submissions", headers=alice, json={"problem_ref": "NOPE"}).status_code == 404
    snap = ok(c.post(f"{base}/submissions", headers=alice, json={"problem_ref": CODE}), 201)
    sid = snap["submission_id"]
    assert c.get(f"{base}/submissions/{sid}", headers=bob).status_code == 404                    # another student's id is not found
    assert ok(c.get(f"{base}/submissions", headers=bob)) == {"items": [], "has_more": False}
    assert [r["submission_id"] for r in ok(c.get(f"{base}/submissions", headers=alice))["items"]] == [sid]

    up = c.post(f"{base}/submissions/{sid}/assets", params={"expected_version": 1}, headers={**alice, "content-type": "image/png"}, content=png())
    asset = ok(up, 201)
    version, aid = asset["transcription_version"], asset["media_asset_id"]
    stale = c.post(f"{base}/submissions/{sid}/assets", params={"expected_version": 1}, headers={**alice, "content-type": "image/png"}, content=png())
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "TRANSCRIPTION_VERSION_CONFLICT"
    assert len(wp8.data) == 1                                                                    # the rejected upload stored nothing

    content = c.get(f"{base}/submissions/{sid}/assets/{aid}/content", headers=alice)
    assert content.status_code == 200 and content.headers["cache-control"] == "private, no-store" and content.content == png()
    assert c.get(f"{base}/submissions/{sid}/assets/{aid}/content", headers=bob).status_code == 404

    region = str(uuid.uuid4())

    def transcribe(data, asset_row):
        return ([{"region_id": region, "media_asset_id": str(asset_row["media_asset_id"]), "page_number": 1, "x_norm": 0.1, "y_norm": 0.1,
                  "width_norm": 0.5, "height_norm": 0.1, "region_type": "MATH_LINE", "reading_order": 0, "confidence": 0.9}],
                [{"plain_text": "x = 2", "latex_text": "x=2", "step_type": "ALGEBRA", "confidence": 0.9, "evidence_ids": [region]}])

    monkeypatch.setattr(media_routes, "TRANSCRIBE_IMAGE", transcribe)
    monkeypatch.setattr(media_routes, "SEGMENT", lambda regions, lines, expected: Transcript(
        expected_version=expected, regions=regions,
        steps=[Step(ordinal=i, plain_text=line["plain_text"], latex_text=line["latex_text"], step_type=line["step_type"],
                    confidence=line["confidence"], evidence_ids=line["evidence_ids"]) for i, line in enumerate(lines, 1)]))
    read = ok(c.post(f"{base}/submissions/{sid}/process", headers=alice, json={"expected_version": version}))
    assert read["status"] == "TRANSCRIPTION_READY" and read["steps"][0]["latex_text"] == "x=2" and "machine_output" not in str(read)
    version = read["transcription_version"]
    step_id = read["steps"][0]["step_id"]

    edited = ok(c.patch(f"{base}/submissions/{sid}/transcription/steps/{step_id}", headers=alice,
                        json={"expected_version": version, "latex_text": "x=3"}))
    assert edited["status"] == "STUDENT_REVIEWING" and edited["steps"][0]["latex_text"] == "x=3"
    version = edited["transcription_version"]

    assert c.post(f"{base}/submissions/{sid}/approve", headers=bob, json={"expected_version": version}).status_code == 404
    approval = ok(c.post(f"{base}/submissions/{sid}/approve", headers=alice, json={"expected_version": version}))
    assert ok(c.post(f"{base}/submissions/{sid}/approve", headers=alice, json={"expected_version": version})) == approval     # idempotent
    attempt = approval["learner_attempt_id"]
    assert ok(c.get(f"{base}/attempts/{attempt}/steps", headers=alice))["steps"][0]["latex_text"] == "x=3"
    assert c.get(f"{base}/attempts/{attempt}/steps", headers=bob).status_code == 404

    monkeypatch.setattr(media_routes, "ANALYSE", lambda view, canonical: [Assessment(
        step_id=view["steps"][0]["step_id"], correctness="CORRECT", alignment_type="MATCHES_SOLUTION_STEP",
        canonical_solution_step_id=canonical["steps"][0]["solution_step_id"], confidence=0.9, why="Matches.", next_action="Continue",
        evidence_ids=view["steps"][0]["evidence_ids"])])
    analysed = ok(c.post(f"{base}/submissions/{sid}/analyse", headers=alice, json={"expected_version": version}))
    assert analysed["status"] == "READY" and analysed["assessments"][0]["correctness"] == "CORRECT" and analysed["assessment_history"] == []
    assert ok(c.get(f"{base}/attempts/{attempt}/steps/{step_id}/assessment", headers=alice))["why"] == "Matches."
    override = c.post(f"{base}/submissions/{sid}/override", headers=alice, json={
        "expected_version": version, "step_id": step_id, "correctness": "INCORRECT", "why": "no", "next_action": "retry"})
    assert override.status_code == 403
    staff = ok(c.post(f"{base}/submissions/{sid}/override", headers=ADMIN, json={
        "expected_version": version, "step_id": step_id, "correctness": "PARTIALLY_CORRECT", "why": "Needs a reason.", "next_action": "Justify"}))
    assert staff["assessments"][0]["source"] == "INSTRUCTOR" and len(staff["assessment_history"]) == 2
    assert ok(c.get(f"{base}/submissions/{sid}/events", headers=alice, params={"after_sequence": 3}))["events"]
    assert c.get(f"{base}/submissions/{sid}/events", headers=bob).status_code == 404

    assert ok(c.delete(f"{base}/submissions/{sid}/assets/{aid}", headers=alice))["purged"] is True
    assert c.get(f"{base}/submissions/{sid}/assets/{aid}/content", headers=alice).status_code == 410
    assert c.delete(f"{base}/submissions/{sid}", headers=bob).status_code == 404
    assert ok(c.delete(f"{base}/submissions/{sid}", headers=alice))["withdrawn"] is True
    assert c.get(f"{base}/submissions/{sid}", headers=alice).status_code == 404
    assert ok(c.get("/v1/learner/attempts", headers=alice))                                    # the approved attempt is still in the history


def test_artifact_journey_runs_without_postgres(runtime):
    c = runtime
    _, alice = register(c, "alice@example.org")
    _, bob = register(c, "bob@example.org")
    plan = {"subject": "ALGEBRA", "topic": "linear equations", "title": "Solve 2x+3=7", "summary": "Two steps",
            "elements": [{"kind": "EQUATION", "id": "eq_1", "latex": "2x+3=7", "reason": "Start"},
                         {"kind": "EQUATION", "id": "eq_2", "latex": "x=2", "reason": "Solve"}],
            "concept_ids": ["concept-1"], "overlays": [{"id": "o1", "caption": "Look here", "explanation_text": "Why",
                                                        "actions": [{"action": "HIGHLIGHT", "targets": ["eq_1"]}]}]}
    assert c.post("/v1/artifacts/requests", json=plan).status_code in (401, 403)
    req = ok(c.post("/v1/artifacts/requests", headers=alice, json=plan), 201)
    rid = req["artifact_request_id"]
    assert c.get(f"/v1/artifacts/requests/{rid}", headers=bob).status_code == 404
    assert [r["artifact_request_id"] for r in ok(c.get("/v1/artifacts/requests", headers=alice))["items"]] == [rid]
    assert ok(c.get("/v1/artifacts/requests", headers=bob))["items"] == []
    assert c.post(f"/v1/artifacts/requests/{rid}/generate", headers=alice, json={}).status_code in (401, 403)

    queue = ok(c.get("/v1/admin/artifacts/requests", headers=ADMIN, params={"status": "REQUESTED"}))["items"]
    assert [q["artifact_request_id"] for q in queue] == [rid]
    bundle = ok(c.post(f"/v1/artifacts/requests/{rid}/generate", headers=ADMIN, json={"publish": False}))
    bid = bundle["artifact_bundle_id"]
    assert bundle["status"] == "DRAFT"
    assert c.get(f"/v1/artifacts/bundles/{bid}", headers=alice).status_code == 404               # drafts are staff-only
    assert ok(c.get(f"/v1/admin/artifacts/bundles/{bid}", headers=ADMIN))["validation_history"]
    assert c.get(f"/v1/admin/artifacts/bundles/{bid}", headers=alice).status_code in (401, 403)

    assert ok(c.post(f"/v1/artifacts/bundles/{bid}/publish", headers=ADMIN))["status"] == "PUBLISHED"
    assert ok(c.get(f"/v1/artifacts/bundles/{bid}", headers=bob))["title"] == "Solve 2x+3=7"
    assets = ok(c.get(f"/v1/artifacts/bundles/{bid}/assets", headers=bob))["assets"]
    assert len(assets) == 4 and all("object_key" not in a for a in assets)
    first = assets[0]
    raw = c.get(first["content_path"], headers=bob)
    assert raw.status_code == 200 and raw.headers["cache-control"] == "private, no-store"
    assert ok(c.get(f"/v1/artifacts/bundles/{bid}/frames", headers=bob))["frames"]
    assert c.get(f"/v1/artifacts/bundles/{bid}/frames/0/content", headers=bob).headers["content-type"] == "image/svg+xml"
    assert ok(c.post(f"/v1/artifacts/bundles/{bid}/validate", headers=bob))["valid"] is True
    found = ok(c.post("/v1/artifacts/search", headers=bob, json={"concept_id": "concept-1"}))["results"]
    assert [r["artifact_bundle_id"] for r in found] == [bid]

    digest = bundle["search_text_sha256"]
    assert c.post(f"/v1/artifacts/bundles/{bid}/index", headers=bob, json={"embedding": vec(0), "dimensions": 1536,
                                                                         "search_text_sha256": digest}).status_code in (401, 403)
    assert ok(c.post(f"/v1/artifacts/bundles/{bid}/index", headers=ADMIN, json={
        "embedding": vec(0), "dimensions": 1536, "search_text_sha256": digest}))["status"] == "INDEXED"
    semantic = ok(c.post("/v1/artifacts/search/semantic", headers=bob, json={"query_embedding": vec(0.1), "query": "x"}))
    assert semantic["status"] == "AVAILABLE" and [r["artifact_bundle_id"] for r in semantic["results"]] == [bid]
    assert c.post("/v1/artifacts/search/semantic", headers=bob, json={"query": "x", "generate_embedding": True}).status_code == 403

    assert ok(c.post(f"/v1/admin/artifacts/bundles/{bid}/retire", headers=ADMIN, json={"reason": "obsolete"}))["status"] == "RETIRED"
    assert c.get(f"/v1/artifacts/bundles/{bid}", headers=bob).status_code == 404
    assert ok(c.post("/v1/artifacts/search", headers=bob, json={}))["results"] == []
    assert ok(c.get("/v1/admin/artifacts/bundles", headers=ADMIN, params={"status": "RETIRED"}))["items"][0]["artifact_bundle_id"] == bid
    reject = ok(c.post("/v1/artifacts/requests", headers=alice, json=plan), 201)["artifact_request_id"]
    assert ok(c.post(f"/v1/admin/artifacts/requests/{reject}/reject", headers=ADMIN, json={"reason": "duplicate"}))["status"] == "REJECTED"
    assert ok(c.get(f"/v1/artifacts/requests/{reject}", headers=alice))["status_reason"] == "duplicate"
    assert c.post("/v1/admin/artifacts/bundles/reindex", headers=ADMIN, json={}).status_code == 409


def test_geometry_journey_runs_without_postgres(runtime):
    c = runtime
    sid_a, alice = register(c, "alice@example.org")
    _, bob = register(c, "bob@example.org")
    scenes = "/v1/geometry-scenes"
    assert c.post(scenes, json=SCENE).status_code in (401, 403)
    created = c.post(scenes, headers={**alice, "Idempotency-Key": "k1"}, json=SCENE)
    assert created.status_code == 201, created.text
    scene = created.json()
    again = c.post(scenes, headers={**alice, "Idempotency-Key": "k1"}, json=SCENE)
    assert again.status_code in (200, 201) and again.json() == {**scene, **{k: v for k, v in again.json().items() if k == "replayed"}}
    assert c.post(scenes, headers={**alice, "Idempotency-Key": "k1"}, json={**SCENE, "seed": 9}).status_code == 409
    assert c.get(f"{scenes}/gate_scene", headers=bob).status_code == 404                           # the owner is the key
    assert c.post(scenes, headers=bob, json=SCENE).status_code == 201                              # bob's own scene with the same id
    assert [s["scene_id"] for s in ok(c.get(scenes, headers=alice))["scenes"]] == ["gate_scene"]
    assert ok(c.get(f"{scenes}/gate_scene", headers=alice))
    assert [f["version"] for f in ok(c.get(f"{scenes}/gate_scene/frames", headers=alice))["frames"]] == [0]
    delta = c.post(f"{scenes}/gate_scene/deltas", headers=alice, json={"expected_version": 0})
    assert delta.status_code in (200, 201), delta.text
    stale = c.post(f"{scenes}/gate_scene/deltas", headers=alice, json={"expected_version": 0})
    assert stale.status_code == 409
    assert c.get(f"{scenes}/gate_scene/versions/1/render", headers=alice).status_code == 200

    assert c.get(f"{scenes}/debug/runs", headers=alice, params={"owner": sid_a}).status_code == 403      # run evidence is staff-only
    repo = stores.get_store("geometry")
    repo.save_run(sid_a, "run_1", {"status": "FAILED", "private": "learner text"})
    assert [r["run_id"] for r in ok(c.get(f"{scenes}/debug/runs", headers=ADMIN, params={"owner": sid_a}))["runs"]] == ["run_1"]
    assert ok(c.get(f"{scenes}/debug/runs/run_1", headers=ADMIN, params={"owner": sid_a}))["private"] == "learner text"
    assert c.get(f"{scenes}/debug/runs/run_1", headers=ADMIN, params={"owner": "someone-else"}).status_code == 404
    reviewed = ok(c.post(f"{scenes}/debug/runs/run_1/review", headers=ADMIN, params={"owner": sid_a}, json={"decision": "ACCEPTED"}))
    assert reviewed["review"]["decision"] == "ACCEPTED"


def test_the_gate_serves_every_wp8_route_from_the_runtime_profile(runtime):
    paths = set(runtime.get("/openapi.json").json()["paths"])
    assert {"/v1/attempt-media/submissions", "/v1/attempt-media/submissions/{sid}", "/v1/artifacts/requests", "/v1/artifacts/search",
            "/v1/geometry-scenes", "/v1/geometry-scenes/interpret", "/v1/admin/artifacts/bundles"} <= paths


def test_the_gate_would_catch_a_route_that_still_uses_sql(runtime, monkeypatch):
    """Negative control: with a WP8 store on Postgres the same route reaches the guarded engine and turns into a 500.
    (The geometry repository binds its engine as a default argument, so it is not switched here: that would reach a real engine.)"""
    _, auth = register(runtime, "control@example.org")
    for flag, path in (("media_store", "/v1/attempt-media/submissions"), ("artifacts_store", "/v1/artifacts/requests")):
        monkeypatch.setattr(settings, flag, "postgres")
        assert runtime.get(path, headers=auth).status_code in (500, 503), path
