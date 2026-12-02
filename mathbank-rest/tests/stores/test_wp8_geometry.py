"""WP8 geometry scenes on DynamoDB (moto): the scene repository contract of the PostgreSQL adapter, owner-partitioned keys, versions
and receipts that commit atomically with the head, immutable run evidence, reviews with history and audit, receipt expiry."""
from __future__ import annotations

import time
import uuid

import pytest
from geometry_scene.errors import GeometryError, InvalidFrame, VersionConflict
from geometry_scene.repository import ReplayConflict, SceneNotFound
from geometry_scene.schemas import SceneInput, StateDelta
from geometry_scene.service import apply_delta, create_scene

from mathbank_rest.models.manual.geometry_runtime import (
    GeometryAudit,
    GeometryReceipt,
    GeometryRun,
    GeometryRunreview,
    GeometryScene,
    GeometryScenever,
)
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.geometry import DynamoDBGeometryStore, errors
from mathbank_rest.stores.geometry.dynamodb import owner_key

PAYLOAD = {
    "scene_id": "geometry_test",
    "objects": {"A": {"type": "POINT"}, "B": {"type": "POINT"}},
    "positions": {"A": [120, 120], "B": [380, 120]},
}
LEARNER = str(uuid.uuid4())
OTHER = str(uuid.uuid4())

pytest_plugins = ("wp8_support",)      # moto tables, in-memory objects and the `wp8` fixture


@pytest.fixture()
def geo(wp8):
    return DynamoDBGeometryStore()


def initial(geo, owner="student:a", key="create", payload=PAYLOAD):
    return geo.create(SceneInput.model_validate(payload), owner, key)[0]


def test_owner_keys_separate_learners_from_staff():
    assert owner_key("admin")[0] == "STAFF#admin"
    assert owner_key(LEARNER) == (f"STUDENT#{LEARNER}", {"student_id": uuid.UUID(LEARNER)})
    assert owner_key(LEARNER.upper())[0] == f"STUDENT#{LEARNER}"             # the key is normalised to lower case
    assert owner_key("student:a")[0] == "STAFF#student:a"


def test_roundtrip_ownership_receipts_and_lineage(geo, wp8):
    base = initial(geo)
    replay, repeated = geo.create(SceneInput.model_validate(PAYLOAD), "student:a", "create")
    assert repeated and replay == base and len(wp8.data) == 2                # the replay wrote nothing
    with pytest.raises(ReplayConflict):
        geo.create(SceneInput.model_validate({**PAYLOAD, "seed": 19}), "student:a", "create")
    candidate = apply_delta(base, StateDelta(expected_version=0))
    assert geo.commit_candidate(candidate, "student:a", 0, "accept", {"solution_step": "step-1"}) == (candidate, False)
    assert geo.commit_candidate(candidate, "student:a", 0, "accept", {"solution_step": "step-1"}) == (candidate, True)
    assert geo.current("geometry_test", "student:a") == candidate
    assert geo.read("geometry_test", 0, "student:a") == base
    assert [f["version"] for f in geo.frames("geometry_test", "student:a")] == [0, 1]
    assert geo.frames("geometry_test", "student:a")[1]["render_path"] == "/v1/geometry-scenes/geometry_test/versions/1/render"
    with pytest.raises(SceneNotFound):
        geo.read("geometry_test", 0, "student:b")
    with pytest.raises(SceneNotFound):
        geo.apply("geometry_test", StateDelta(expected_version=1), "student:b")
    with pytest.raises(SceneNotFound):
        geo.current("geometry_test", "student:b")
    with pytest.raises(VersionConflict):
        geo.apply("geometry_test", StateDelta(expected_version=0), "student:a")
    version = typed.require(GeometryScenever, "STAFF#student:a", "SCENE#geometry_test#V#00000001")
    assert version.resolve("lineage") == {"solution_step": "step-1"}
    head = typed.require(GeometryScene, "STAFF#student:a", "SCENE#geometry_test")
    assert head.current_version == 1 and head.staff_principal == "student:a"


def test_a_chosen_scene_id_cannot_reveal_another_owner(geo):
    initial(geo, LEARNER, "k1")
    # the same id under another owner is that owner's own, new scene; nothing is learned about the first one
    other = initial(geo, OTHER, "k2")
    assert other.scene_state.scene_id == "geometry_test"
    assert geo.current("geometry_test", OTHER) == other
    with pytest.raises(VersionConflict):                                     # a clash is reported only for the caller's own ids
        initial(geo, LEARNER, "k3")
    assert typed.require(GeometryScene, f"STUDENT#{LEARNER}", "SCENE#geometry_test").student_id == uuid.UUID(LEARNER)


def test_create_without_an_id_generates_one_and_lists_the_owners_scenes(geo):
    no_id = {k: v for k, v in PAYLOAD.items() if k != "scene_id"}
    one = geo.create(SceneInput.model_validate(no_id), LEARNER, "a")[0]
    two = geo.create(SceneInput.model_validate(no_id), LEARNER, "b")[0]
    geo.create(SceneInput.model_validate(no_id), OTHER, "c")
    assert one.scene_state.scene_id.startswith("scene_") and one.scene_state.scene_id != two.scene_state.scene_id
    listed = geo.list_scenes(LEARNER)
    assert [s["scene_id"] for s in listed] == [two.scene_state.scene_id, one.scene_state.scene_id]   # newest first
    assert all(s["current_version"] == 0 for s in listed) and len(geo.list_scenes(OTHER)) == 1
    assert geo.list_scenes("admin") == []
    with pytest.raises(GeometryError):
        geo.list_scenes(LEARNER, 0)


def test_a_lost_cas_race_commits_nothing_and_removes_its_objects(geo, wp8, monkeypatch):
    initial(geo)
    stale = geo._head("geometry_test", "student:a")
    geo.apply("geometry_test", StateDelta(expected_version=0), "student:a", "one")
    assert len(wp8.data) == 4
    with monkeypatch.context() as patch:
        patch.setattr(geo, "_head", lambda *a, **k: stale)                   # the second writer still sees version 0
        with pytest.raises(VersionConflict):
            geo.apply("geometry_test", StateDelta(expected_version=0), "student:a", "two")
    assert len(wp8.data) == 4                                                # its two uploads were deleted again
    assert typed.get(GeometryReceipt, "STAFF#student:a", "RECEIPT#two") is None
    assert geo.current("geometry_test", "student:a").version == 1


def test_same_receipt_race_replays_the_winner(geo, wp8, monkeypatch):
    first = initial(geo, key="same")
    real, looked = geo._replay, []

    def lookup(*args, **kwargs):                                            # the loser looked before the winner committed
        looked.append(1)
        return None if len(looked) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(geo, "_replay", lookup)
    again, replayed = geo.create(SceneInput.model_validate(PAYLOAD), "student:a", "same")
    assert replayed is True and again == first and len(wp8.data) == 2


def test_interpretation_preflight_matches_candidate_request_receipt(geo):
    body = {"goal": "show points", "initial": PAYLOAD, "seed": 17}
    assert geo.lookup_receipt("learner", "interpret-once", "interpret", body) is None
    frame = create_scene(SceneInput.model_validate(PAYLOAD))
    assert geo.commit_candidate(frame, "learner", None, "interpret-once", {"run_id": "run"}, request_body=body) == (frame, False)
    reordered = dict(reversed(list(body.items())))
    assert geo.lookup_receipt("learner", "interpret-once", "interpret", reordered) == frame
    assert geo.lookup_receipt("another", "interpret-once", "interpret", body) is None
    assert geo.commit_candidate(frame, "learner", None, "interpret-once", {"run_id": "different"}, request_body=body) == (frame, True)
    with pytest.raises(ReplayConflict):
        geo.lookup_receipt("learner", "interpret-once", "interpret", {**body, "seed": 19})
    with pytest.raises(ReplayConflict):
        geo.lookup_receipt("learner", "interpret-once", "create", body)
    with pytest.raises(GeometryError):
        geo.lookup_receipt("learner", "", "interpret", body)


def test_an_expired_receipt_is_treated_as_absent(geo, monkeypatch):
    initial(geo, key="old")
    pk = "STAFF#student:a"
    ddb.client().update_item(TableName=ddb.table_name("geometry"), Key={"PK": {"S": pk}, "SK": {"S": "RECEIPT#old"}},
                             UpdateExpression="SET #t = :t", ExpressionAttributeNames={"#t": "ttl"},
                             ExpressionAttributeValues={":t": {"N": str(int(time.time()) - 5)}})
    assert geo.lookup_receipt("student:a", "old", "create", None) is None     # TTL deletion is asynchronous: the reader checks it
    with pytest.raises(VersionConflict):                                      # the scene exists, so the key cannot recreate it
        initial(geo, key="old")


def test_upload_failure_leaves_no_state(geo, wp8, monkeypatch):
    original = wp8.put_bytes

    def fail_second(data, suffix):
        if suffix == "svg":
            raise OSError("write failed")
        return original(data, suffix)

    from mathbank_rest import object_store

    monkeypatch.setattr(object_store, "put_bytes", fail_second)
    with pytest.raises(errors.GeometryStorageError):
        initial(geo)
    assert wp8.data == {}
    assert typed.get(GeometryScene, "STAFF#student:a", "SCENE#geometry_test") is None


def test_a_failed_transaction_after_upload_deletes_the_objects(geo, wp8, monkeypatch):
    def broken(ops, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(ddb, "transact", broken)
    with pytest.raises(errors.GeometryStorageError):
        initial(geo)
    assert wp8.data == {}


def test_protected_immutable_run_evidence_and_reviews(geo, wp8):
    evidence = {"status": "FAILED", "diagnostics": ["private"], "candidate": None}
    assert geo.save_run("student:a", "run", evidence) == {"run_id": "run"}
    geo.save_run("student:a", "run", evidence)
    assert len(wp8.data) == 1                                                 # the identical evidence is not stored twice
    assert geo.read_run("student:a", "run") == evidence
    with pytest.raises(SceneNotFound):
        geo.read_run("student:b", "run")
    with pytest.raises(ReplayConflict):
        geo.save_run("student:a", "run", {"different": True})
    with pytest.raises(GeometryError):
        geo.save_run("student:a", "bad#id", evidence)

    assert [r["run_id"] for r in geo.list_runs_by_review("NONE")] == ["run"]
    assert geo.review_run("student:a", "run", {"decision": "REJECTED", "note": "wrong"}, "staff-7") == {
        "run_id": "run", "review": {"decision": "REJECTED", "note": "wrong"}}
    geo.review_run("student:a", "run", {"decision": "ACCEPTED", "note": ""}, "staff-8")
    assert geo.read_run("student:a", "run") == evidence                      # the evidence never changes
    assert geo.list_runs("student:a")[0]["review"]["decision"] == "ACCEPTED"
    assert geo.list_runs("student:b") == []
    assert geo.list_runs_by_review("NONE") == [] and geo.list_runs_by_review("REJECTED") == []
    triage = geo.list_runs_by_review("ACCEPTED")
    assert [(r["run_id"], r["owner"]) for r in triage] == [("run", "student:a")]
    run = typed.require(GeometryRun, "STAFF#student:a", "RUN#run")
    assert run.review_count == 2 and run.reviewed_by == "staff-8" and run.evidence_hash
    history = typed.query(GeometryRunreview, "STAFF#student:a", sk_begins="RUN#run#REVIEW#", limit=10).items
    assert [(h.decision, h.reviewed_by) for h in history] == [("REJECTED", "staff-7"), ("ACCEPTED", "staff-8")]
    audits = typed.query("geometry", f"AUDIT#GEOMETRY#{ddb.now_iso()[:4]}{ddb.now_iso()[5:7]}", limit=10).items
    assert [a.actor for a in audits if isinstance(a, GeometryAudit)] == ["staff-7", "staff-8"]
    with pytest.raises(SceneNotFound):
        geo.review_run("student:a", "missing", {"decision": "ACCEPTED"})
    with pytest.raises(GeometryError):
        geo.review_run("student:a", "run", {"decision": "MAYBE"})
    with pytest.raises(GeometryError):
        geo.list_runs_by_review("BOGUS")

    asset = next(iter(wp8.data))
    wp8.data[asset] = b'{"corrupt":true}'
    with pytest.raises(errors.GeometryStorageError):
        geo.read_run("student:a", "run")


def test_invalid_candidate_never_advances_the_head(geo):
    base = initial(geo)
    candidate = apply_delta(base, StateDelta(expected_version=0)).model_copy(update={"svg": "<svg></svg>"})
    with pytest.raises(InvalidFrame):
        geo.commit_candidate(candidate, "student:a", 0, "invalid")
    assert geo.current("geometry_test", "student:a") == base
    failed = typed.query(GeometryRun, "STAFF#student:a", sk_begins="RUN#failed_", limit=5).items
    assert len(failed) == 1 and failed[0].status == "FAILED_CANDIDATE"
    assert typed.get(GeometryScenever, "STAFF#student:a", "SCENE#geometry_test#V#00000001") is None


def test_a_corrupt_stored_frame_is_reported_not_served(geo, wp8):
    initial(geo)
    frame_key = next(k for k in wp8.data if k.endswith(".json"))
    wp8.data[frame_key] = wp8.data[frame_key] + b" "
    with pytest.raises(errors.GeometryStorageError):
        geo.current("geometry_test", "student:a")
