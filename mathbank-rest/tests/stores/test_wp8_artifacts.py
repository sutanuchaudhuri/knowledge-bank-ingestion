"""WP8 artifacts on DynamoDB (moto): requests, generation into a bundle (one transaction), the lifecycle (publish, retire,
reactivate, delete), lineage sentinels, learner/staff visibility, privacy of the frozen spec and object keys, and search through
S3 Vectors (in-memory store) with the bundle recheck."""
from __future__ import annotations

import math
import uuid

import pytest
from test_wp5_solve import PROBLEM_ID, seed_content
from wp8_support import ADMIN, new_student

from mathbank_rest import artifact_runtime as ar
from mathbank_rest.artifact_runtime import ArtifactError
from mathbank_rest.models.manual.artifacts import ArtifactsAudit, ArtifactsBundle, ArtifactsUnique
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.artifacts.dynamodb import DynamoDBArtifactsStore
from mathbank_rest.vector_catalog import DIMENSIONS, Family
from mathbank_rest.vector_store import MemoryVectorStore, set_vector_store_for_tests

PROFILE = {"provider": "direct_openai", "model": "text-embedding-3-small", "dimensions": 1536}

pytest_plugins = ("wp8_support",)      # moto tables, in-memory objects and the `wp8` fixture


def plan_payload(subject="ALGEBRA", **extra):
    elements = {
        "ALGEBRA": [
            {"kind": "EQUATION", "id": "eq_line_1", "latex": "2x+3=7", "reason": "Starting equation",
             "terms": [{"id": "term_x", "latex": "2x"}, {"id": "term_rest", "latex": "+3=7"}], "linked_step_id": "step-1"},
            {"kind": "EQUATION", "id": "eq_line_2", "latex": "x=2", "reason": "Subtract then divide"}],
        "GEOMETRY": [
            {"kind": "POINT", "id": "point_A", "x": 150, "y": 180, "label": "A"},
            {"kind": "POINT", "id": "point_B", "x": 400, "y": 180, "label": "B"},
            {"kind": "SEGMENT", "id": "segment_AB", "start": "point_A", "end": "point_B"}],
    }[subject]
    return {"subject": subject, "topic": "linear equations", "title": f"{subject} demonstration", "summary": "Instructional test",
            "elements": elements, "concept_ids": ["concept-1"], "skill_ids": ["skill-1"], "theorem_ids": [],
            "overlays": [{"id": "focus_1", "caption": "Identify the active part", "linked_step_id": "step-1",
                          "explanation_text": "Reasoning here", "concept_tag": "linear equations",
                          "actions": [{"action": "HIGHLIGHT", "targets": [elements[0]["id"]]}]}], **extra}


def plan(subject="ALGEBRA", **extra) -> ar.ArtifactPlan:
    return ar.ArtifactPlan.model_validate(plan_payload(subject, **extra))


@pytest.fixture()
def arts(wp8, monkeypatch):
    monkeypatch.setattr(ar, "embedding_profile", lambda: dict(PROFILE))
    seed_content()
    return DynamoDBArtifactsStore()


@pytest.fixture()
def vectors():
    st = MemoryVectorStore()
    set_vector_store_for_tests(st)
    yield st
    set_vector_store_for_tests(None)


def err(exc: pytest.ExceptionInfo) -> tuple[int, str]:
    return exc.value.status_code, exc.value.code


def vec(angle: float) -> list[float]:
    out = [0.0] * DIMENSIONS
    out[0], out[1] = math.cos(angle), math.sin(angle)
    return out


def generated(arts, *, publish=False, owner=None, **extra):
    req = arts.create_request(plan(**extra), owner or ADMIN)
    bundle = arts.generate_request(req["artifact_request_id"], ADMIN, publish)
    return req, bundle


def sha(arts, bundle_id) -> str:
    return arts.get_bundle(bundle_id, ADMIN)["search_text_sha256"]


def index_body(arts, bundle_id, vector):
    return ar.IndexBody(embedding=vector, model=PROFILE["model"], dimensions=1536, search_text_sha256=sha(arts, bundle_id))


def test_request_validation_and_owner_scoping(arts):
    alice, bob = new_student(), new_student()
    with pytest.raises(ArtifactError) as exc:
        arts.create_request(plan(linked_problem_id=str(uuid.uuid4())), alice)
    assert err(exc) == (422, "INVALID_PROBLEM_REFERENCE")
    invalid = ar.ArtifactPlan.model_validate({**plan_payload(), "overlays": [{
        "id": "o", "caption": "c", "explanation_text": "e", "actions": [{"action": "HIGHLIGHT", "targets": ["missing_element"]}]}]})
    with pytest.raises(ArtifactError) as exc:
        arts.create_request(invalid, alice)
    assert err(exc) == (422, "INVALID_ARTIFACT_PLAN")

    mine = arts.create_request(plan(linked_problem_id=PROBLEM_ID), alice)
    assert mine["status"] == "REQUESTED" and mine["owner_student_id"] == alice["student_id"] and mine["spec"]["topic"] == "linear equations"
    assert arts.get_request(mine["artifact_request_id"], alice)["spec"]["title"] == "ALGEBRA demonstration"
    with pytest.raises(ArtifactError) as exc:                              # the frozen spec is private to its owner and staff
        arts.get_request(mine["artifact_request_id"], bob)
    assert err(exc) == (404, "REQUEST_NOT_FOUND")
    assert arts.get_request(mine["artifact_request_id"], ADMIN)["owner_student_id"] == alice["student_id"]

    staff_req = arts.create_request(plan("GEOMETRY"), ADMIN)
    assert staff_req["owner_student_id"] is None
    assert [r["artifact_request_id"] for r in arts.list_requests(alice, 10, 0)["items"]] == [mine["artifact_request_id"]]
    assert arts.list_requests(bob, 10, 0) == {"items": [], "has_more": False}
    with pytest.raises(ArtifactError) as exc:
        arts.list_requests(ADMIN, 10, 0)
    assert err(exc) == (403, "STUDENT_REQUIRED")

    queue = arts.list_admin_requests(ADMIN, status=None, subject=None, owner_student_id=None, limit=10, offset=0)["items"]
    assert {q["artifact_request_id"] for q in queue} == {mine["artifact_request_id"], staff_req["artifact_request_id"]}
    only_geo = arts.list_admin_requests(ADMIN, status="REQUESTED", subject="GEOMETRY", owner_student_id=None, limit=10, offset=0)["items"]
    assert [q["artifact_request_id"] for q in only_geo] == [staff_req["artifact_request_id"]]
    by_owner = arts.list_admin_requests(ADMIN, status=None, subject=None, owner_student_id=alice["student_id"], limit=10, offset=0)["items"]
    assert [q["artifact_request_id"] for q in by_owner] == [mine["artifact_request_id"]]
    with pytest.raises(ArtifactError) as exc:
        arts.list_admin_requests(alice, status=None, subject=None, owner_student_id=None, limit=10, offset=0)
    assert err(exc) == (403, "ADMIN_REQUIRED")


def test_reject_is_staff_only_and_single_shot(arts):
    alice = new_student()
    req = arts.create_request(plan(), alice)
    rid = req["artifact_request_id"]
    with pytest.raises(ArtifactError) as exc:
        arts.reject_request(rid, "no", alice)
    assert err(exc) == (403, "ADMIN_REQUIRED")
    rejected = arts.reject_request(rid, "Not instructional", ADMIN)
    assert rejected["status"] == "REJECTED" and rejected["status_reason"] == "Not instructional" and rejected["decided_by"] == "staff-1"
    with pytest.raises(ArtifactError) as exc:
        arts.reject_request(rid, "again", ADMIN)
    assert err(exc) == (409, "REQUEST_NOT_REJECTABLE")
    with pytest.raises(ArtifactError) as exc:
        arts.generate_request(rid, ADMIN)
    assert err(exc) == (409, "REQUEST_NOT_GENERATABLE")
    assert arts.list_admin_requests(ADMIN, status="REJECTED", subject=None, owner_student_id=None, limit=5, offset=0)["items"][0]["status"] == "REJECTED"
    audits = typed.query("artifacts", f"AUDIT#ARTIFACTS#{ddb.now_iso()[:4]}{ddb.now_iso()[5:7]}", limit=20).items
    assert [a.action for a in audits if isinstance(a, ArtifactsAudit)] == ["REJECT_REQUEST"]


def test_generation_is_staff_only_atomic_and_idempotent(arts, wp8):
    alice = new_student()
    req = arts.create_request(plan(), alice)
    rid = req["artifact_request_id"]
    with pytest.raises(ArtifactError) as exc:
        arts.generate_request(rid, alice)
    assert err(exc) == (403, "ADMIN_REQUIRED")
    assert not wp8.data                                                   # nothing written before the check

    bundle = arts.generate_request(rid, ADMIN)
    bid = bundle["artifact_bundle_id"]
    assert bundle["status"] == "DRAFT" and bundle["version"] == 1 and bundle["artifact_request_id"] == rid
    assert len(wp8.data) == 4                                             # svg, latex card, manifest, manim export
    assert arts.get_request(rid, ADMIN)["status"] == "GENERATED" and arts.get_request(rid, ADMIN)["bundle_id"] == bid
    again = arts.generate_request(rid, ADMIN)                             # replay returns the same bundle, writes nothing
    assert again["artifact_bundle_id"] == bid and len(wp8.data) == 4
    item = typed.require(ArtifactsBundle, f"BUNDLE#{bid}", "META")
    assert item.owner_student_id == uuid.UUID(alice["student_id"]) and item.root_bundle_id == uuid.UUID(bid)
    assert typed.get(ArtifactsUnique, f"UNIQUE#bundle_request#{rid}", "UNIQUE").bundle_id == uuid.UUID(bid)

    with pytest.raises(ArtifactError) as exc:                             # a learner never sees a draft, not even their own
        arts.get_bundle(bid, alice)
    assert err(exc) == (404, "BUNDLE_NOT_FOUND")
    assert arts.get_bundle(bid, ADMIN)["review_state"] == "VALIDATED"


def test_a_failed_generation_leaves_no_objects(arts, wp8, monkeypatch):
    req = arts.create_request(plan(), new_student())
    rid = req["artifact_request_id"]
    original = DynamoDBArtifactsStore._generation_ops

    def broken(self, *a, **k):
        original(self, *a, **k)
        raise ArtifactError("BOOM", "after uploads", 500)

    monkeypatch.setattr(DynamoDBArtifactsStore, "_generation_ops", broken)
    # the exception happens after the objects were written: they must be removed again
    with pytest.raises(ArtifactError):
        arts.generate_request(rid, ADMIN)
    assert arts.get_request(rid, ADMIN)["status"] == "REQUESTED" and not wp8.data


def test_assets_frames_and_validation_never_expose_object_keys(arts, wp8):
    _, bundle = generated(arts, publish=True)
    bid, alice = bundle["artifact_bundle_id"], new_student()
    assets = arts.list_assets(bid, alice)
    assert sorted(a["asset_type"] for a in assets) == ["FRAME_SEQUENCE", "LATEX_CARD", "MANIM_EXPORT_SPEC", "SVG_DIAGRAM"]
    assert all("object_key" not in a and "bucket" not in a for a in assets)
    svg = next(a for a in assets if a["asset_type"] == "SVG_DIAGRAM")
    meta, data = arts.get_asset_bytes(bid, svg["artifact_asset_id"], alice)
    assert meta["mime_type"] == "image/svg+xml" and data.startswith(b"<svg") or b"<svg" in data[:200]
    with pytest.raises(ArtifactError) as exc:
        arts.get_asset_bytes(bid, uuid.uuid4(), alice)
    assert err(exc) == (404, "ASSET_NOT_FOUND")
    manifest = arts.get_frames(bid, alice)
    assert manifest["frames"][0]["content_path"].endswith("/frames/0/content")
    assert b"<svg" in arts.get_frame_svg(bid, 0, alice)
    with pytest.raises(ArtifactError) as exc:
        arts.get_frame_svg(bid, 99, alice)
    assert err(exc) == (404, "FRAME_NOT_FOUND")

    assert arts.validate_bundle(bid, alice)["valid"] is True               # learners may validate but nothing is recorded
    assert arts.get_bundle_detail(bid, ADMIN)["validation_history"].__len__() == 1
    assert arts.validate_bundle(bid, ADMIN)["valid"] is True
    detail = arts.get_bundle_detail(bid, ADMIN)
    assert len(detail["validation_history"]) == 2 and detail["child_count"] == 0 and "source_spec" not in detail
    with pytest.raises(ArtifactError) as exc:
        arts.get_bundle_detail(bid, alice)
    assert err(exc) == (403, "ADMIN_REQUIRED")

    tampered = next(k for k, v in wp8.data.items() if v == data)
    wp8.data[tampered] = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
    with pytest.raises(ArtifactError) as exc:
        arts.get_asset_bytes(bid, svg["artifact_asset_id"], alice)
    assert err(exc) == (503, "ASSET_INTEGRITY_FAILED")


def test_publish_retire_reactivate_and_delete(arts, wp8):
    _, bundle = generated(arts)
    bid, alice = bundle["artifact_bundle_id"], new_student()
    with pytest.raises(ArtifactError) as exc:
        arts.publish_bundle(bid, alice)
    assert err(exc) == (403, "ADMIN_REQUIRED")
    published = arts.publish_bundle(bid, ADMIN)
    assert published["status"] == "PUBLISHED" and published["published_at"] and arts.get_bundle(bid, alice)["status"] == "PUBLISHED"
    first_published_at = published["published_at"]
    assert arts.publish_bundle(bid, ADMIN)["published_at"] == first_published_at      # publish is idempotent

    with pytest.raises(ArtifactError) as exc:
        arts.delete_bundle(bid, ADMIN)
    assert err(exc) == (409, "BUNDLE_NOT_DELETABLE")
    arts.retire_bundle(bid, "Wrong diagram", ADMIN)
    with pytest.raises(ArtifactError) as exc:
        arts.get_bundle(bid, alice)
    assert err(exc) == (404, "BUNDLE_NOT_FOUND")
    detail = arts.get_bundle_detail(bid, ADMIN)
    assert detail["status"] == "RETIRED" and detail["retired_reason"] == "Wrong diagram"
    with pytest.raises(ArtifactError) as exc:
        arts.publish_bundle(bid, ADMIN)
    assert err(exc) == (409, "BUNDLE_RETIRED")
    with pytest.raises(ArtifactError) as exc:
        arts.retire_bundle(bid, "again", ADMIN)                           # only a published bundle can be retired
    assert err(exc) == (409, "INVALID_BUNDLE_STATE")
    assert arts.reactivate_bundle(bid, ADMIN)["status"] == "PUBLISHED"
    assert arts.get_bundle(bid, alice)["status"] == "PUBLISHED"

    other_req, draft = generated(arts)
    did = draft["artifact_bundle_id"]
    assert wp8.data
    before = len(wp8.data)
    assert arts.delete_bundle(did, ADMIN) == {"deleted": True, "artifact_bundle_id": did}
    assert len(wp8.data) == before - 4
    with pytest.raises(ArtifactError) as exc:
        arts.get_bundle(did, ADMIN)
    assert err(exc) == (404, "BUNDLE_NOT_FOUND")
    assert arts.get_request(other_req["artifact_request_id"], ADMIN)["status"] == "REQUESTED"       # can be generated again
    assert arts.generate_request(other_req["artifact_request_id"], ADMIN)["status"] == "DRAFT"
    audits = typed.query("artifacts", f"AUDIT#ARTIFACTS#{ddb.now_iso()[:4]}{ddb.now_iso()[5:7]}", limit=50).items
    assert {"GENERATE", "PUBLISH", "RETIRE", "REACTIVATE", "DELETE_DRAFT"} <= {a.action for a in audits if isinstance(a, ArtifactsAudit)}


def test_lineage_versions_and_sentinels(arts):
    _, parent = generated(arts, publish=True)
    pid = parent["artifact_bundle_id"]
    child_req = arts.create_request(plan(parent_bundle_id=pid), ADMIN)
    child = arts.generate_request(child_req["artifact_request_id"], ADMIN)
    assert child["version"] == 2 and child["parent_bundle_id"] == pid
    assert arts.get_bundle_detail(pid, ADMIN)["child_count"] == 1
    assert arts.get_bundle_detail(child["artifact_bundle_id"], ADMIN)["root_bundle_id"] == pid

    sibling_req = arts.create_request(plan(parent_bundle_id=pid), ADMIN)
    with pytest.raises(ArtifactError) as exc:                              # two children of one parent cannot both be version 2
        arts.generate_request(sibling_req["artifact_request_id"], ADMIN)
    assert err(exc) == (409, "LINEAGE_VERSION_TAKEN")
    assert arts.get_request(sibling_req["artifact_request_id"], ADMIN)["status"] == "REQUESTED"

    wrong = arts.create_request(plan("GEOMETRY", parent_bundle_id=pid), ADMIN)
    with pytest.raises(ArtifactError) as exc:
        arts.generate_request(wrong["artifact_request_id"], ADMIN)
    assert err(exc)[1] == "INVALID_LINEAGE"
    with pytest.raises(ArtifactError) as exc:                              # a bundle with children cannot be deleted
        arts.delete_bundle(pid, ADMIN)
    assert err(exc)[1] == "BUNDLE_NOT_DELETABLE"
    missing = arts.create_request(plan(parent_bundle_id=str(uuid.uuid4())), ADMIN)
    with pytest.raises(ArtifactError) as exc:
        arts.generate_request(missing["artifact_request_id"], ADMIN)
    assert err(exc)[1] == "INVALID_LINEAGE"


def test_browse_and_lexical_search_respect_status(arts):
    _, algebra = generated(arts, publish=True)
    _, geometry = generated(arts, publish=True, subject="GEOMETRY")
    _, draft = generated(arts)
    alice = new_student()
    body = ar.SearchBody()
    learner_view = arts.search_bundles(body, alice)
    assert {r["artifact_bundle_id"] for r in learner_view["results"]} == {algebra["artifact_bundle_id"], geometry["artifact_bundle_id"]}
    staff_view = arts.search_bundles(body, ADMIN)
    assert draft["artifact_bundle_id"] in {r["artifact_bundle_id"] for r in staff_view["results"]} and len(staff_view["results"]) == 3
    only_geo = arts.search_bundles(ar.SearchBody(subject="GEOMETRY"), alice)["results"]
    assert [r["artifact_bundle_id"] for r in only_geo] == [geometry["artifact_bundle_id"]]
    by_tag = arts.search_bundles(ar.SearchBody(concept_id="concept-1", asset_type="LATEX_CARD"), alice)["results"]
    assert [r["artifact_bundle_id"] for r in by_tag] == [algebra["artifact_bundle_id"]]       # only the algebra plan has a LaTeX card
    assert arts.search_bundles(ar.SearchBody(concept_id="unknown-concept"), alice)["results"] == []
    ranked = arts.search_bundles(ar.SearchBody(query="geometry demonstration"), alice)["results"]
    assert ranked[0]["artifact_bundle_id"] == geometry["artifact_bundle_id"]
    assert arts.search_bundles(ar.SearchBody(query="nothing-matches-this"), alice)["results"] == []
    listing = arts.list_bundles(ADMIN, status="DRAFT", subject=None, limit=10, offset=0)
    assert [b["artifact_bundle_id"] for b in listing["items"]] == [draft["artifact_bundle_id"]]
    matching = arts.list_bundles(ADMIN, status=None, subject=None, q="geometry", limit=10, offset=0)["items"]
    assert [b["artifact_bundle_id"] for b in matching] == [geometry["artifact_bundle_id"]]
    assert arts.list_bundles(ADMIN, status=None, subject=None, q="no such text", limit=10, offset=0)["items"] == []
    with pytest.raises(ArtifactError) as exc:
        arts.list_bundles(alice, status=None, subject=None, limit=10, offset=0)
    assert err(exc) == (403, "ADMIN_REQUIRED")

    arts.retire_bundle(algebra["artifact_bundle_id"], "bad", ADMIN)
    assert {r["artifact_bundle_id"] for r in arts.search_bundles(body, alice)["results"]} == {geometry["artifact_bundle_id"]}
    assert arts.search_bundles(ar.SearchBody(concept_id="concept-1"), alice)["results"][0]["artifact_bundle_id"] == geometry["artifact_bundle_id"]


def test_semantic_search_rechecks_the_bundle_and_moves_the_vector_on_publish(arts, vectors):
    alice, bob = new_student(), new_student()
    _, mine = generated(arts, owner=alice)                                # a draft generated from alice's own request
    mid = mine["artifact_bundle_id"]
    with pytest.raises(ArtifactError) as exc:
        arts.index_bundle(mid, ar.IndexBody(embedding=vec(0), model=PROFILE["model"], dimensions=1536, search_text_sha256="0" * 64), ADMIN)
    assert err(exc) == (409, "STALE_SEARCH_TEXT")
    with pytest.raises(ArtifactError) as exc:
        arts.index_bundle(mid, index_body(arts, mid, vec(0)), alice)
    assert err(exc) == (403, "ADMIN_REQUIRED")
    out = arts.index_bundle(mid, index_body(arts, mid, vec(0)), ADMIN)
    assert out["status"] == "INDEXED"
    assert vectors.get(Family.ARTIFACT_PRIVATE, [mid]) and not vectors.get(Family.ARTIFACT_PUBLIC, [mid])      # owned draft: private index
    assert arts.get_bundle_detail(mid, ADMIN)["embedding"]["index_name"] == Family.ARTIFACT_PRIVATE.index_name

    query = ar.SearchBody(query_embedding=vec(0.05))
    assert arts.search_bundles(query, alice, semantic=True)["status"] == "UNAVAILABLE"        # a learner never searches drafts
    arts.publish_bundle(mid, ADMIN)
    assert vectors.get(Family.ARTIFACT_PUBLIC, [mid]) and not vectors.get(Family.ARTIFACT_PRIVATE, [mid])     # moved to public on publish
    for viewer in (alice, bob):
        hit = arts.search_bundles(query, viewer, semantic=True)
        assert [r["artifact_bundle_id"] for r in hit["results"]] == [mid] and hit["results"][0]["score"] > 0.99

    similar = arts.find_similar(mid, ar.SearchBody(), bob)
    assert similar["status"] == "UNAVAILABLE" and similar["reason"] == "NO_INDEXED_VECTORS_FOR_FILTERS"      # only itself is indexed
    _, other = generated(arts, publish=True, subject="GEOMETRY")
    oid = other["artifact_bundle_id"]
    arts.index_bundle(oid, index_body(arts, oid, vec(0.3)), ADMIN)
    assert [r["artifact_bundle_id"] for r in arts.find_similar(mid, ar.SearchBody(), bob)["results"]] == [oid]

    arts.retire_bundle(oid, "withdrawn", ADMIN)                            # stays indexed but is filtered by status and the recheck
    assert [r["artifact_bundle_id"] for r in arts.search_bundles(query, bob, semantic=True)["results"]] == [mid]
    staff = arts.search_bundles(query, ADMIN, semantic=True)
    assert {r["artifact_bundle_id"] for r in staff["results"]} == {mid, oid}
    arts.reactivate_bundle(oid, ADMIN)
    assert {r["artifact_bundle_id"] for r in arts.search_bundles(query, bob, semantic=True)["results"]} == {mid, oid}

    with pytest.raises(ArtifactError) as exc:
        arts.search_bundles(ar.SearchBody(query="x", generate_embedding=True), bob, semantic=True)
    assert err(exc) == (403, "EMBEDDING_GENERATION_STAFF_ONLY")
    with pytest.raises(ArtifactError) as exc:
        arts.reindex_bundles(ar.ReindexBody(), ADMIN)
    assert err(exc) == (409, "REINDEX_NOT_NEEDED_ON_DYNAMODB")


def test_deleting_a_draft_removes_its_vector(arts, vectors):
    _, draft = generated(arts)
    did = draft["artifact_bundle_id"]
    arts.index_bundle(did, index_body(arts, did, vec(0)), ADMIN)
    assert vectors.get(Family.ARTIFACT_PUBLIC, [did])
    arts.delete_bundle(did, ADMIN)
    assert not vectors.get(Family.ARTIFACT_PUBLIC, [did]) and not vectors.get(Family.ARTIFACT_PRIVATE, [did])
