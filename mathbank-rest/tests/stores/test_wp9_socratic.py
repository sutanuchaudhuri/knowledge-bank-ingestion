"""WP9 Socratic Studio store on moto (``mb-socratic`` + ``mb-audit`` + the ``mb-content`` sources): drafts with revision conflicts,
owner scoping, idempotent receipts, archive/rename/history, strategy reviews, previews (CAS on ``state_version``, replay, TTL,
private fields), and the rule that a mutation and its audit row are one transaction."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi import HTTPException
from wp9_support import TABLES, all_items, create_table

from mathbank_rest import stores
from mathbank_rest.config import settings
from mathbank_rest.models.ddb.content import (
    ContentAct,
    ContentActKey,
    ContentProblem,
    ContentRouteptr,
    ContentRouterel,
    ContentSolution,
)
from mathbank_rest.socratic_auth import StaffActor
from mathbank_rest.socratic_contracts import (
    ArchiveWorkflow,
    CreateWorkflow,
    PreviewCommand,
    Program,
    RenameWorkflow,
    Respond,
    ReviewStrategy,
    Simulate,
    Transition,
    UpdateWorkflow,
    initial_program,
)
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.audit import DynamoDBAuditStore
from mathbank_rest.stores.socratic import DynamoDBSocraticStore

NOW = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
SHA = "c" * 64
CODE = "FIXTURE_Q01"
PROBLEM_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "wp9-problem"))
SOLUTION_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "wp9-solution"))
ROUTE_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "wp9-route"))
ACT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "wp9-activity"))
STATEMENT = "Find x when 2x = 2."
SOLUTION_MD = "  Divide both sides by 2.  "
ANSWER_KEY_SENTINEL = "SECRET-EXPLANATION-SENTINEL"

AUTHOR = StaffActor(actor_id="staff-author", username="author", capabilities=["author", "preview"])
OTHER = StaffActor(actor_id="staff-other", username="other", capabilities=["author", "preview"])
REVIEWER = StaffActor(actor_id="staff-reviewer", username="rev", capabilities=["review_pedagogy"])


def key() -> str:
    return "k" + uuid.uuid4().hex[:20]


def put_raw(item: dict) -> None:
    ddb.put_item("socratic", item)


def seed_strategies() -> None:
    put_raw({"PK": "META#SCHEMA", "SK": "META", "type": "META", "schema": "dynamodb-v1", "seeded_strategies": 3, "domains": 2})
    for domain in ("Algebra", "Geometry"):
        put_raw({"PK": f"DOMAIN#{domain}", "SK": "DOMAIN", "type": "DOMAIN", "GSI1PK": "DOMAINS", "GSI1SK": domain, "code": domain,
                 "label": domain})
    for code, domain in (("ALG_PATTERN", "Algebra"), ("ALG_ISOLATE", "Algebra"), ("GEO_CONSTRUCT", "Geometry")):
        put_raw({"PK": f"STRATEGY#{code}", "SK": "STRATEGY", "type": "STRATEGY", "GSI1PK": "STRATEGIES",
                 "GSI1SK": f"DOMAIN#{domain}#CODE#{code}", "code": code, "domain": domain, "label": code.title(), "status": "DRAFT",
                 "phases": ["EXPLORE", "CONSOLIDATE"], "provenance": "seed"})


def seed_content(statement: str = STATEMENT) -> None:
    typed.put(ContentProblem.model_validate({
        "PK": f"PROBLEM#{CODE}", "SK": "META", "type": "PROBLEM", "canonical_code": CODE, "problem_id": PROBLEM_ID, "problem_number": 1,
        "paper_code": "P", "paper_id": str(uuid.uuid4()), "statement_text": statement, "competition": {
            "competition_id": str(uuid.uuid4()), "external_code": "AMC10", "level": "L1", "name": "AMC 10"}, "images": [],
        "content_sha256": SHA, "src_rev": 1, "created_at": NOW, "updated_at": NOW, "visibility": "ACTIVE", "year": 2020}))
    typed.put(ContentSolution.model_validate({
        "PK": f"PROBLEM#{CODE}", "SK": f"KEY#SOLUTION#TEXTBOOK#0001#{SOLUTION_ID}", "type": "SOLUTION", "content_sha256": SHA,
        "created_at": NOW, "problem_id": PROBLEM_ID, "revision": 1, "solution_id": SOLUTION_ID, "solution_kind": "TEXTBOOK", "src_rev": 1,
        "verification_status": "UNVERIFIED", "body_markdown": SOLUTION_MD}))
    from mathbank_rest.route_compiler import source_hash

    sh = source_hash({"solution_id": SOLUTION_ID, "statement_text": statement, "source": SOLUTION_MD.strip(" "),
                      "verification_status": "UNVERIFIED"})
    typed.put(ContentRouterel(
        PK=f"ROUTEREL#{ROUTE_ID}", SK="META", approach_name="Direct", content_sha256=SHA, difficulty_level=1, generator_version="g",
        problem_code=CODE, problem_id=PROBLEM_ID, published_at=NOW, release_version=1, route_release_id=ROUTE_ID,
        s3_learner_key="l", s3_server_key="s", solution_id=SOLUTION_ID, source_content_hash="ch", source_hash=sh, src_rev=1,
        status="PUBLISHED", step_count=1))
    typed.put(ContentRouteptr(PK=f"PROBLEM#{CODE}", SK=f"ROUTE#9#9999#01#999998#{ROUTE_ID}", content_sha256=SHA, difficulty_level=1,
                              preferred_for_tutoring=False, release_version=1, route_release_id=ROUTE_ID, solution_id=SOLUTION_ID,
                              src_rev=1, verification_status="UNVERIFIED"))
    typed.put(ContentAct.model_validate({
        "PK": f"ACT#{ACT_ID}", "SK": "META", "type": "ACT", "activity_id": ACT_ID, "activity_type": "MCQ", "prompt": "Pick x.",
        "options": ["x = 1", "x = 2"], "estimated_seconds": 30, "source_type": "PRECOMPILED", "persistence_mode": "STATIC",
        "status": "ACTIVE", "content_sha256": SHA, "src_rev": 1, "created_at": NOW}))
    typed.put(ContentActKey.model_validate({
        "PK": f"ACT#{ACT_ID}", "SK": "KEY", "type": "ACT_KEY", "activity_id": ACT_ID, "content_sha256": SHA, "src_rev": 1,
        "correctness_policy": {"schema": "activity-key/v1", "kind": "single", "answer": 0, "tolerance": None, "explanation": "e"},
        "source_correctness_policy": {"correct_index": 0, "explanation": ANSWER_KEY_SENTINEL, "hints": ["Think.", "Divide."]}}))


@pytest.fixture()
def world(content_table, monkeypatch):
    for ctx in TABLES:
        create_table(content_table, ctx)
    stores.reset_for_tests()
    monkeypatch.setattr(settings, "socratic_auth_mode", "local")
    seed_strategies()
    seed_content()
    return DynamoDBSocraticStore()


@pytest.fixture()
def store(world):
    return world


def sourced_program(*, activity: bool = True, solution: bool = True, route: bool = True) -> Program:
    data = initial_program("ALG_PATTERN").model_dump(mode="json")
    data["source"] = {"problem_code": CODE, **({"solution_id": SOLUTION_ID, "solution_revision": 1} if solution else {}),
                      **({"route_release_id": ROUTE_ID} if route and solution else {})}
    if activity:
        data["nodes"].insert(1, {"key": "quiz", "label": "Quiz", "type": "QUIZ", "prompt": "Answer.", "activity_ref": ACT_ID})
        data["edges"] = [
            {"from_key": "start", "to_key": "quiz", "outcome": "ALWAYS", "priority": 0},
            {"from_key": "quiz", "to_key": "complete", "outcome": "SUCCESS", "priority": 0},
            {"from_key": "quiz", "to_key": "quiz", "outcome": "RETRY", "priority": 0},
            {"from_key": "quiz", "to_key": "review", "outcome": "UNCERTAIN", "priority": 0},
            {"from_key": "review", "to_key": "complete", "outcome": "ALWAYS", "priority": 0}]
    return Program.model_validate(data)


def create(store, actor=AUTHOR, title="Draft", domain="Algebra"):
    return store.create_workflow(CreateWorkflow(title=title, domain=domain), actor, key())


def save(store, wf, program, actor=AUTHOR, k=None):
    return store.update_workflow(wf.workflow_id, UpdateWorkflow(expected_hash=wf.content_hash, program=program), actor, k or key())


def status_of(exc: pytest.ExceptionInfo) -> tuple[int, str]:
    return exc.value.status_code, exc.value.detail["code"]


# ------------------------------------------------------------------------------------------------- strategies and health

def test_strategies_are_listed_by_domain_then_code(store):
    assert [(s.domain, s.code) for s in store.list_strategies()] == [
        ("Algebra", "ALG_ISOLATE"), ("Algebra", "ALG_PATTERN"), ("Geometry", "GEO_CONSTRUCT")]
    assert all(s.status == "DRAFT" and s.phases == ["EXPLORE", "CONSOLIDATE"] for s in store.list_strategies())


def test_readiness_follows_the_schema_marker(store):
    store.read_ready()
    ddb.client().delete_item(TableName=ddb.table_name("socratic"), Key={"PK": {"S": "META#SCHEMA"}, "SK": {"S": "META"}})
    with pytest.raises(HTTPException) as exc:
        store.read_ready()
    assert exc.value.status_code == 503


# ------------------------------------------------------------------------------------------------- create and replay

def test_create_is_one_transaction_with_revision_receipt_and_audit(store):
    k = key()
    wf = store.create_workflow(CreateWorkflow(title="T", domain="Algebra"), AUTHOR, k)
    assert wf.revision == 1 and wf.prototype_only and wf.program.strategy_code == "ALG_ISOLATE"
    by_type = {}
    for item in all_items("socratic"):
        by_type.setdefault(item["type"], []).append(item)
    assert {t: len(v) for t, v in by_type.items() if t in ("WORKFLOW", "REVISION", "COMMAND")} == {"WORKFLOW": 1, "REVISION": 1, "COMMAND": 1}
    workflow = by_type["WORKFLOW"][0]
    assert workflow["PK"] == f"WF#{wf.workflow_id}" and workflow["GSI1PK"] == f"OWNER#{AUTHOR.actor_id}"
    assert workflow["GSI1SK"].startswith("ACTIVE#") and workflow["version"] == 1
    assert by_type["REVISION"][0]["SK"] == "REV#0000000001"
    assert by_type["COMMAND"][0]["SK"] == f"CMD#CREATE#{k}" and by_type["COMMAND"][0]["PK"] == f"OWNER#{AUTHOR.actor_id}"
    (audit,) = [i for i in all_items("audit")]
    assert audit["action"] == "SOCRATIC_DRAFT_SAVED" and audit["entity_type"] == "SOCRATIC_WORKFLOW"
    assert audit["entity_id"] == str(wf.workflow_id) and audit["request_id"] == k and audit["actor_id"] == AUTHOR.actor_id
    assert audit["after_state"] == {"revision": 1, "content_hash": wf.content_hash, "prototype_only": True}


def test_create_replays_the_receipt_and_rejects_a_different_body(store):
    k = key()
    first = store.create_workflow(CreateWorkflow(title="T", domain="Algebra"), AUTHOR, k)
    again = store.create_workflow(CreateWorkflow(title="T", domain="Algebra"), AUTHOR, k)
    assert again.workflow_id == first.workflow_id and len(store.list_workflows(AUTHOR, 10)["workflows"]) == 1
    assert len(all_items("audit")) == 1
    with pytest.raises(HTTPException) as exc:
        store.create_workflow(CreateWorkflow(title="Other", domain="Algebra"), AUTHOR, k)
    assert status_of(exc) == (409, "SOCRATIC_IDEMPOTENCY_CONFLICT")
    # the same key under another owner is another receipt
    assert store.create_workflow(CreateWorkflow(title="T", domain="Algebra"), OTHER, k).workflow_id != first.workflow_id


def test_create_rejects_an_unknown_domain(store):
    with pytest.raises(HTTPException) as exc:
        store.create_workflow(CreateWorkflow(title="T", domain="Nowhere"), AUTHOR, key())
    assert status_of(exc) == (422, "SOCRATIC_DOMAIN_INVALID")
    assert all_items("audit") == []


def test_a_concurrent_identical_create_is_answered_by_the_winner(store, monkeypatch):
    """The pre-read sees no receipt, the receipt Put then loses the race: the loser replays what the winner stored."""
    k = key()
    body = CreateWorkflow(title="T", domain="Algebra")
    winner = {}
    real = store._replay
    calls = {"n": 0}

    def racy(actor, sk, request_hash):
        calls["n"] += 1
        if calls["n"] == 1:
            winner["wf"] = store.create_workflow(body, actor, k)       # a concurrent identical request commits first
            return None
        return real(actor, sk, request_hash)

    monkeypatch.setattr(store, "_replay", racy)
    loser = store.create_workflow(body, AUTHOR, k)
    assert loser.workflow_id == winner["wf"].workflow_id
    assert len([i for i in all_items("socratic") if i["type"] == "WORKFLOW"]) == 1 and len(all_items("audit")) == 1


# ------------------------------------------------------------------------------------------------- reads and ownership

def test_a_draft_of_someone_else_is_not_found(store):
    wf = create(store)
    for call in (lambda: store.get_workflow(wf.workflow_id, OTHER), lambda: store.list_workflow_revisions(wf.workflow_id, OTHER),
                 lambda: store.validate_workflow(wf.workflow_id, wf.content_hash, OTHER),
                 lambda: store.update_workflow(wf.workflow_id, UpdateWorkflow(expected_hash=wf.content_hash, program=wf.program), OTHER, key())):
        with pytest.raises(HTTPException) as exc:
            call()
        assert status_of(exc) == (404, "SOCRATIC_DRAFT_NOT_FOUND")
    assert store.list_workflows(OTHER, 10)["workflows"] == []


def test_list_pages_newest_first_by_offset_and_token(store):
    made = [create(store, title=f"d{i}") for i in range(5)]
    page = store.list_workflows(AUTHOR, 2)
    assert [w.title for w in page["workflows"]] == ["d4", "d3"] and page["has_more"] and page["next_token"]
    second = store.list_workflows(AUTHOR, 2, 2)
    assert [w.title for w in second["workflows"]] == ["d2", "d1"] and second["has_more"]
    tail = store.list_workflows(AUTHOR, 2, next_token=second["next_token"])
    assert [w.title for w in tail["workflows"]] == ["d0"] and not tail["has_more"] and tail["next_token"] is None
    assert str(made[4].workflow_id) == str(page["workflows"][0].workflow_id)
    with pytest.raises(HTTPException) as exc:
        store.list_workflows(AUTHOR, 2, 5000)
    assert exc.value.status_code == 422


# ------------------------------------------------------------------------------------------------- update, conflicts, sources

def test_update_appends_a_revision_and_fences_on_the_hash(store):
    wf = create(store)
    updated = save(store, wf, sourced_program(activity=False, solution=False))
    assert updated.revision == 2 and updated.content_hash != wf.content_hash
    assert store.get_workflow(wf.workflow_id, AUTHOR).revision == 2
    assert store.get_workflow(wf.workflow_id, AUTHOR, 1).content_hash == wf.content_hash     # immutable history
    with pytest.raises(HTTPException) as exc:                                               # saving from the old hash
        save(store, wf, sourced_program(activity=False, solution=False))
    assert status_of(exc) == (409, "SOCRATIC_DRAFT_STALE")
    assert [r["revision"] for r in store.list_workflow_revisions(wf.workflow_id, AUTHOR)["revisions"]] == [2, 1]
    assert {a["action"] for a in all_items("audit")} == {"SOCRATIC_DRAFT_SAVED"} and len(all_items("audit")) == 2


def test_a_lost_update_race_leaves_no_revision_receipt_or_audit_row(store, monkeypatch):
    """Two writers with the same expected hash: the second one's transaction fails as a whole."""
    wf = create(store)
    program = sourced_program(activity=False, solution=False)
    real_load = __import__("mathbank_rest.stores.socratic.drafts", fromlist=["load_workflow"]).load_workflow
    stale = real_load(wf.workflow_id, AUTHOR)
    save(store, wf, program)                                           # writer one commits
    before = (len(all_items("socratic")), len(all_items("audit")))
    monkeypatch.setattr("mathbank_rest.stores.socratic.drafts.load_workflow", lambda *_: stale)   # writer two read before it
    with pytest.raises(HTTPException) as exc:
        store.update_workflow(wf.workflow_id, UpdateWorkflow(expected_hash=wf.content_hash, program=program), AUTHOR, key())
    assert status_of(exc) == (409, "SOCRATIC_DRAFT_STALE")
    assert (len(all_items("socratic")), len(all_items("audit"))) == before


def test_update_replays_by_key_and_rejects_the_key_with_another_body(store):
    wf = create(store)
    k = key()
    program = sourced_program(activity=False, solution=False)
    one = store.update_workflow(wf.workflow_id, UpdateWorkflow(expected_hash=wf.content_hash, program=program), AUTHOR, k)
    two = store.update_workflow(wf.workflow_id, UpdateWorkflow(expected_hash=wf.content_hash, program=program), AUTHOR, k)
    assert two.revision == one.revision == 2 and len(all_items("audit")) == 2
    with pytest.raises(HTTPException) as exc:
        store.update_workflow(wf.workflow_id, UpdateWorkflow(expected_hash=one.content_hash, program=program), AUTHOR, k)
    assert status_of(exc) == (409, "SOCRATIC_IDEMPOTENCY_CONFLICT")


def test_the_dependency_snapshot_pins_the_canonical_sources(store):
    wf = create(store)
    saved = save(store, wf, sourced_program())
    deps = typed.require(__import__("mathbank_rest.models.manual.socratic", fromlist=["RevisionItem"]).RevisionItem,
                         f"WF#{wf.workflow_id}", "REV#0000000002").resolve("dependencies")
    assert deps["strategy"]["code"] == "ALG_PATTERN" and deps["source"]["problem_code"] == CODE
    assert deps["source"]["solution_revision"] == 1 and deps["source"]["route"]["status"] == "PUBLISHED"
    assert len(deps["source"]["statement_hash"]) == 64 and len(deps["source"]["solution_hash"]) == 64
    assert saved.program.source.route_release_id is not None


def test_changed_source_content_is_stale_until_explicitly_reselected(store):
    wf = create(store)
    saved = save(store, wf, sourced_program())
    seed_content("Find y when 3y = 3.")                                  # the statement changes in mb-content
    with pytest.raises(HTTPException) as exc:
        save(store, saved, sourced_program())                            # same source reference: must reselect
    assert status_of(exc) == (409, "SOCRATIC_SOURCE_STALE")


def test_unknown_source_references_are_rejected(store):
    wf = create(store)
    bad = sourced_program()
    bad.source.problem_code = "NOPE"
    with pytest.raises(HTTPException) as exc:
        save(store, wf, bad)
    assert status_of(exc) == (422, "SOCRATIC_SOURCE_INVALID")
    wrong_revision = sourced_program()
    wrong_revision.source.solution_revision = 7
    with pytest.raises(HTTPException) as exc:
        save(store, wf, wrong_revision)
    assert status_of(exc) == (409, "SOCRATIC_SOURCE_STALE")


def test_a_strategy_of_another_domain_is_a_mismatch(store):
    wf = create(store)
    program = sourced_program(activity=False, solution=False)
    program.strategy_code = "GEO_CONSTRUCT"
    with pytest.raises(HTTPException) as exc:
        save(store, wf, program)
    assert status_of(exc) == (422, "SOCRATIC_STRATEGY_MISMATCH")


def test_validate_reports_findings_without_writing(store):
    wf = create(store)
    report = store.validate_workflow(wf.workflow_id, wf.content_hash, AUTHOR)
    assert not report.valid and "Select an explicit canonical solution revision." in report.findings
    saved = save(store, wf, sourced_program())
    assert store.validate_workflow(wf.workflow_id, saved.content_hash, AUTHOR).valid
    with pytest.raises(HTTPException) as exc:
        store.validate_workflow(wf.workflow_id, wf.content_hash, AUTHOR)
    assert status_of(exc) == (409, "SOCRATIC_DRAFT_STALE")
    assert len(all_items("audit")) == 2


# ------------------------------------------------------------------------------------------------- rename, archive

def test_rename_saves_a_new_revision_and_changes_the_hash(store):
    wf = create(store, title="Old")
    renamed = store.rename_workflow(wf.workflow_id, RenameWorkflow(expected_hash=wf.content_hash, title="New"), AUTHOR, key())
    assert renamed.title == "New" and renamed.revision == 2 and renamed.content_hash != wf.content_hash
    assert store.list_workflows(AUTHOR, 5)["workflows"][0].title == "New"
    assert {a["action"] for a in all_items("audit")} == {"SOCRATIC_DRAFT_SAVED", "SOCRATIC_DRAFT_RENAMED"}


def test_archive_hides_from_the_default_list_blocks_saves_and_reactivates(store):
    wf = create(store)
    other = create(store, title="stays")
    archived = store.archive_workflow(wf.workflow_id, ArchiveWorkflow(expected_hash=wf.content_hash), AUTHOR, key())
    assert archived.workflow_id == wf.workflow_id
    assert [w.title for w in store.list_workflows(AUTHOR, 10)["workflows"]] == ["stays"]
    assert [str(w.workflow_id) for w in store.list_workflows(AUTHOR, 10, archived=True)["workflows"]] == [str(wf.workflow_id)]
    assert store.get_workflow(wf.workflow_id, AUTHOR).workflow_id == wf.workflow_id          # still readable
    again = store.archive_workflow(wf.workflow_id, ArchiveWorkflow(expected_hash=wf.content_hash), AUTHOR, key())
    assert again.workflow_id == wf.workflow_id                                                # already archived: idempotent
    with pytest.raises(HTTPException) as exc:
        save(store, wf, sourced_program(activity=False, solution=False))
    assert status_of(exc) == (409, "SOCRATIC_DRAFT_ARCHIVED")
    store.reactivate_workflow(wf.workflow_id, ArchiveWorkflow(expected_hash=wf.content_hash), AUTHOR, key())
    assert {w.title for w in store.list_workflows(AUTHOR, 10)["workflows"]} == {"Draft", "stays"}
    assert store.list_workflows(AUTHOR, 10, archived=True)["workflows"] == []
    assert save(store, wf, sourced_program(activity=False, solution=False)).revision == 2
    assert other.workflow_id != wf.workflow_id


def test_archive_needs_the_current_hash(store):
    wf = create(store)
    with pytest.raises(HTTPException) as exc:
        store.archive_workflow(wf.workflow_id, ArchiveWorkflow(expected_hash="0" * 64), AUTHOR, key())
    assert exc.value.status_code == 409
    assert store.list_workflows(AUTHOR, 10)["workflows"]


# ------------------------------------------------------------------------------------------------- strategy reviews

def test_strategy_reviews_are_recorded_listed_and_idempotent(store):
    k = key()
    first = store.record_strategy_review("ALG_PATTERN", ReviewStrategy(decision="NEEDS_CHANGES", notes="fix phases"), REVIEWER, k)
    replay = store.record_strategy_review("ALG_PATTERN", ReviewStrategy(decision="NEEDS_CHANGES", notes="fix phases"), REVIEWER, k)
    assert replay["review_id"] == first["review_id"]
    second = store.record_strategy_review("ALG_PATTERN", ReviewStrategy(decision="APPROVED"), REVIEWER, key())
    page = store.list_strategy_reviews("ALG_PATTERN")
    assert [r["review_id"] for r in page["reviews"]] == [second["review_id"], first["review_id"]]
    assert page["latest_decision"] == "APPROVED"
    assert [a["action"] for a in all_items("audit")].count("SOCRATIC_STRATEGY_REVIEWED") == 2
    assert {a["entity_type"] for a in all_items("audit")} == {"SOCRATIC_STRATEGY"}
    with pytest.raises(HTTPException) as exc:
        store.record_strategy_review("ALG_PATTERN", ReviewStrategy(decision="REJECTED"), REVIEWER, k)
    assert status_of(exc) == (409, "SOCRATIC_IDEMPOTENCY_CONFLICT")
    with pytest.raises(HTTPException) as exc:
        store.record_strategy_review("NOPE", ReviewStrategy(decision="APPROVED"), REVIEWER, key())
    assert status_of(exc) == (404, "SOCRATIC_STRATEGY_NOT_FOUND")
    # the strategy item itself is untouched (immutable)
    assert typed.require(__import__("mathbank_rest.models.manual.socratic", fromlist=["StrategyItem"]).StrategyItem,
                         "STRATEGY#ALG_PATTERN", "STRATEGY").status == "DRAFT"


# ------------------------------------------------------------------------------------------------- previews

def start(store, wf, actor=AUTHOR, **kw):
    return store.start_preview(wf.workflow_id, Simulate(expected_hash=wf.content_hash, **kw), actor)


def cmd(version: int, k: str | None = None) -> dict:
    return {"expected_version": version, "idempotency_key": k or key()}


@pytest.fixture()
def drafted(store):
    wf = create(store)
    return save(store, wf, sourced_program())


def correct_response(preview) -> Respond:
    return Respond(current_node_key="quiz", activity_id=preview["activity"]["activity_id"],
                   activity_revision=preview["activity"]["revision"], response={"selected_keys": ["0"]}, **cmd(preview["state_version"]))


def test_start_pins_the_hash_and_never_exposes_answer_keys(store, drafted):
    preview = start(store, drafted, start_node_key=None)
    assert preview["state_version"] == 1 and preview["status"] == "ACTIVE" and preview["current_node"]["key"] == "start"
    quiz = start(store, drafted, start_node_key="quiz")
    assert quiz["current_node"]["key"] == "quiz" and quiz["activity"]["options"] == [{"key": "0", "text": "x = 1"}, {"key": "1", "text": "x = 2"}]
    assert ANSWER_KEY_SENTINEL not in repr(quiz) and "policy" not in repr(quiz)
    audit = [a for a in all_items("audit") if a["action"] == "SOCRATIC_PREVIEW_STARTED"]
    assert len(audit) == 2 and audit[0]["entity_id"] == str(drafted.workflow_id)
    item = next(i for i in all_items("socratic") if i["type"] == "PREVIEW" and i["PK"] == f"PREVIEW#{quiz['preview_id']}")
    assert item["synthetic"] is True and item["ttl"] > 0 and item["GSI2PK"] == f"OWNER#{AUTHOR.actor_id}#WF#{drafted.workflow_id}"
    assert item["activity_snapshot"]["quiz"]["policy"]["explanation"] == ANSWER_KEY_SENTINEL        # private, stored only server side


def test_start_rejects_a_stale_hash_an_invalid_start_and_a_foreign_draft(store, drafted):
    with pytest.raises(HTTPException) as exc:
        store.start_preview(drafted.workflow_id, Simulate(expected_hash="0" * 64), AUTHOR)
    assert status_of(exc) == (409, "SOCRATIC_DRAFT_STALE")
    with pytest.raises(HTTPException) as exc:
        start(store, drafted, start_node_key="complete")
    assert status_of(exc) == (422, "SOCRATIC_START_INVALID")
    with pytest.raises(HTTPException) as exc:
        start(store, drafted, OTHER)
    assert status_of(exc) == (404, "SOCRATIC_DRAFT_NOT_FOUND")


def test_respond_advances_by_cas_records_history_and_replays_by_key(store, drafted):
    preview = start(store, drafted, start_node_key="quiz")
    body = correct_response(preview)
    done = store.respond_preview(uuid.UUID(preview["preview_id"]), body, AUTHOR)
    assert done["status"] == "COMPLETE" and done["state_version"] == 2 and done["current_node"]["key"] == "complete"
    assert done["history"][-1]["outcome"] == "SUCCESS" and done["history"][-1]["decision_source"].startswith("DETERMINISTIC_EVALUATION")
    again = store.respond_preview(uuid.UUID(preview["preview_id"]), body, AUTHOR)
    assert again == done                                               # same key, same request: the stored response
    assert len([i for i in all_items("socratic") if i["type"] == "PREVIEW_EVENT" and i["PK"] == f"PREVIEW#{preview['preview_id']}"]) == 2
    other_body = Respond(current_node_key="quiz", activity_id=preview["activity"]["activity_id"],
                         activity_revision=preview["activity"]["revision"], response={"selected_keys": ["1"]},
                         expected_version=1, idempotency_key=body.idempotency_key)
    with pytest.raises(HTTPException) as exc:
        store.respond_preview(uuid.UUID(preview["preview_id"]), other_body, AUTHOR)
    assert status_of(exc) == (409, "SOCRATIC_IDEMPOTENCY_CONFLICT")
    assert store.get_preview(uuid.UUID(preview["preview_id"]), AUTHOR)["state_version"] == 2


def test_a_command_with_an_old_version_is_stale_and_writes_nothing(store, drafted):
    preview = start(store, drafted, start_node_key="quiz")
    pid = uuid.UUID(preview["preview_id"])
    store.assist_preview(pid, PreviewCommand(**cmd(1)), AUTHOR)
    audit_before, items_before = len(all_items("audit")), len(all_items("socratic"))
    with pytest.raises(HTTPException) as exc:
        store.assist_preview(pid, PreviewCommand(**cmd(1)), AUTHOR)       # raced: version 1 is no longer current
    assert status_of(exc) == (409, "SOCRATIC_PREVIEW_STALE")
    assert (len(all_items("audit")), len(all_items("socratic"))) == (audit_before, items_before)


def test_losing_the_cas_race_inside_the_transaction_is_a_stale_preview(store, drafted, monkeypatch):
    """The command read version 1, then another writer advanced the preview: the conditional update fails as a whole."""
    preview = start(store, drafted, start_node_key="quiz")
    pid = uuid.UUID(preview["preview_id"])
    stale = store._load(pid, AUTHOR)
    store.assist_preview(pid, PreviewCommand(**cmd(1)), AUTHOR)           # the winner
    audit_before = len(all_items("audit"))
    with monkeypatch.context() as patched:
        patched.setattr(store, "_load", lambda *_a, **_k: stale)
        with pytest.raises(HTTPException) as exc:
            store.reveal_preview(pid, PreviewCommand(**cmd(1)), AUTHOR)
    assert status_of(exc) == (409, "SOCRATIC_PREVIEW_STALE")
    assert len(all_items("audit")) == audit_before
    assert store.get_preview(pid, AUTHOR)["state_version"] == 2


def test_help_reveal_transition_and_close(store, drafted):
    preview = start(store, drafted, start_node_key="quiz")
    pid = uuid.UUID(preview["preview_id"])
    helped = store.assist_preview(pid, PreviewCommand(**cmd(1)), AUTHOR)
    assert helped["help"] == {"level": 1, "text": "Think.", "assisted": True} and helped["state_version"] == 2
    revealed = store.reveal_preview(pid, PreviewCommand(**cmd(2)), AUTHOR)
    assert ANSWER_KEY_SENTINEL in revealed["feedback"]                    # an explicit reveal is the only disclosure
    moved = store.transition_preview(pid, Transition(outcome="UNCERTAIN", **cmd(3)), AUTHOR)
    assert moved["current_node"]["key"] == "review" and moved["history"][-1]["decision_source"].startswith("STAFF_SIMULATION")
    closed = store.close_preview(pid, PreviewCommand(**cmd(4)), AUTHOR)
    assert closed["status"] == "COMPLETE" and closed["state_version"] == 5
    with pytest.raises(HTTPException) as exc:
        store.assist_preview(pid, PreviewCommand(**cmd(5)), AUTHOR)
    assert status_of(exc) == (409, "SOCRATIC_PREVIEW_COMPLETE")
    assert "SOCRATIC_PREVIEW_CLOSED" in {a["action"] for a in all_items("audit")}
    shown = store.get_preview(pid, AUTHOR)
    assert shown["history"][0]["decision_source"] == "ASSISTANCE" and len(shown["history"]) == 4


def test_saving_the_draft_invalidates_its_previews(store, drafted):
    preview = start(store, drafted, start_node_key="quiz")
    changed = sourced_program()
    changed.max_transitions = 20
    save(store, drafted, changed)                                          # a new revision: new hash
    with pytest.raises(HTTPException) as exc:
        store.assist_preview(uuid.UUID(preview["preview_id"]), PreviewCommand(**cmd(1)), AUTHOR)
    assert status_of(exc) == (409, "SOCRATIC_PREVIEW_DRAFT_CHANGED")


def test_previews_are_owner_scoped_and_expire(store, drafted):
    preview = start(store, drafted, start_node_key="quiz")
    pid = uuid.UUID(preview["preview_id"])
    with pytest.raises(HTTPException) as exc:
        store.get_preview(pid, OTHER)
    assert status_of(exc) == (404, "SOCRATIC_PREVIEW_NOT_FOUND")
    ddb.client().update_item(TableName=ddb.table_name("socratic"), Key={"PK": {"S": f"PREVIEW#{pid}"}, "SK": {"S": "PREVIEW"}},
                             UpdateExpression="SET #t = :t", ExpressionAttributeNames={"#t": "ttl"},
                             ExpressionAttributeValues={":t": {"N": "1"}})
    with pytest.raises(HTTPException) as exc:
        store.get_preview(pid, AUTHOR)
    assert status_of(exc) == (404, "SOCRATIC_PREVIEW_NOT_FOUND")


def test_the_preview_list_is_owner_scoped_and_carries_no_private_fields(store, drafted):
    first, second = start(store, drafted, start_node_key="quiz"), start(store, drafted)
    page = store.list_workflow_previews(drafted.workflow_id, AUTHOR)
    assert [p["preview_id"] for p in page["previews"]] == [second["preview_id"], first["preview_id"]]
    assert set(page["previews"][0]) == {"preview_id", "workflow_revision", "content_hash", "state_version", "status", "created_at"}
    assert ANSWER_KEY_SENTINEL not in repr(page)
    with pytest.raises(HTTPException) as exc:
        store.list_workflow_previews(drafted.workflow_id, OTHER)
    assert exc.value.status_code == 404


# ------------------------------------------------------------------------------------------------- resources and migration

def test_resources_list_references_only_and_find_by_exact_code(store):
    page = store.list_resources(CODE, 10, 0)
    (resource,) = page["resources"]
    assert resource["canonical_code"] == CODE and resource["solutions"][0]["revision"] == 1
    assert resource["routes"] == [{"route_release_id": ROUTE_ID, "solution_id": SOLUTION_ID, "status": "PUBLISHED", "approach_name": "Direct"}]
    assert "Divide" not in repr(page) and "body" not in repr(page)
    assert store.list_resources("nothing-like-this", 10, 0) == {"resources": [], "has_more": False}


def test_migrated_items_are_read_and_replayed(store):
    """Items written by the migration (``mathbank-db/aws/dynamo/specs/staff.py``) work with the runtime store."""
    wf_id, owner, k = str(uuid.uuid4()), "legacy-owner", "legacy-key"
    program = initial_program("ALG_PATTERN").model_dump(mode="json")
    deps = {"strategy": {"code": "ALG_PATTERN", "domain": "Algebra", "label": "Alg_Pattern", "status": "DRAFT",
                         "phases": ["EXPLORE", "CONSOLIDATE"], "provenance": "seed"}, "source": {}}
    from mathbank_rest.socratic_contracts import content_digest

    digest = content_digest({"title": "Legacy", "domain": "Algebra", "program": program, "dependencies": deps})
    put_raw({"PK": f"WF#{wf_id}", "SK": "WF", "type": "WORKFLOW", "GSI1PK": f"OWNER#{owner}", "GSI1SK": f"ACTIVE#2026-01-01T00:00:00.000000Z#{wf_id}",
             "workflow_id": wf_id, "owner_id": owner, "title": "Legacy", "domain": "Algebra", "revision": 1, "content_hash": digest,
             "prototype_only": True, "created_at": "2026-01-01T00:00:00.000000Z", "updated_at": "2026-01-01T00:00:00.000000Z", "version": 1})
    put_raw({"PK": f"WF#{wf_id}", "SK": "REV#0000000001", "type": "REVISION", "workflow_id": wf_id, "revision": 1, "content_hash": digest,
             "author_id": owner, "strategy_code": "ALG_PATTERN", "program": program, "dependencies": deps,
             "created_at": "2026-01-01T00:00:00.000000Z"})
    put_raw({"PK": f"OWNER#{owner}", "SK": f"CMD#CREATE#{k}", "type": "COMMAND", "owner_id": owner, "operation": "CREATE", "idempotency_key": k,
             "request_hash": content_digest(CreateWorkflow(title="Legacy", domain="Algebra").model_dump(mode="json")), "workflow_id": wf_id,
             "revision": 1, "content_hash": digest, "created_at": "2026-01-01T00:00:00.000000Z"})
    legacy = StaffActor(actor_id=owner, username="legacy", capabilities=["author"])
    got = store.get_workflow(uuid.UUID(wf_id), legacy)
    assert got.title == "Legacy" and got.content_hash == digest
    assert store.create_workflow(CreateWorkflow(title="Legacy", domain="Algebra"), legacy, k).workflow_id == uuid.UUID(wf_id)
    updated = store.update_workflow(uuid.UUID(wf_id), UpdateWorkflow(expected_hash=digest, program=Program.model_validate(program)), legacy, key())
    assert updated.revision == 2


def test_frozen_store_serves_reads_and_rejects_writes(store):
    wf = create(store)
    frozen = stores.FrozenProxy("socratic", store)
    assert frozen.get_workflow(wf.workflow_id, AUTHOR).workflow_id == wf.workflow_id
    from mathbank_rest.stores.errors import StoreFrozen

    with pytest.raises(StoreFrozen):
        frozen.create_workflow(CreateWorkflow(title="x", domain="Algebra"), AUTHOR, key())
    assert DynamoDBAuditStore  # the audit writer the store appends to


def test_storage_failures_are_sanitized(store, monkeypatch):
    from botocore.exceptions import ClientError

    def boom(*_a, **_k):
        raise ClientError({"Error": {"Code": "InternalServerError", "Message": "arn:aws:dynamodb:secret-table"}}, "Query")

    monkeypatch.setattr(ddb, "query_page", boom)
    with pytest.raises(HTTPException) as exc:
        store.list_strategies()
    assert status_of(exc) == (503, "SOCRATIC_STORAGE_UNAVAILABLE") and "secret" not in repr(exc.value.detail)


# ------------------------------------------------------------------------------------------------- model invariants (ORC-S05/S06)

def test_preview_event_and_receipt_models_enforce_the_postgres_checks():
    from pydantic import ValidationError

    from mathbank_rest.models.manual.socratic import CommandItem, PreviewEventItem, PreviewItem

    pid = str(uuid.uuid4())
    base = {"PK": f"PREVIEW#{pid}", "SK": "EV#0000000002", "preview_id": pid, "state_version": 2, "action": "ASSIST", "idempotency_key": "k",
            "request_hash": "h", "node_key": "n", "decision_source": "ASSISTANCE", "reason": "r", "assisted": True, "created_at": NOW}
    assert PreviewEventItem.model_validate(base).action == "ASSIST"
    for bad in ({"action": "DELETE"}, {"idempotency_key": None}, {"action": "START"}, {"outcome": "MAYBE"}):
        with pytest.raises(ValidationError):
            PreviewEventItem.model_validate({**base, **bad})
    assert PreviewEventItem.model_validate({**base, "action": "START", "idempotency_key": None, "SK": "EV#0000000001"}).action == "START"
    preview = {"PK": f"PREVIEW#{pid}", "SK": "PREVIEW", "preview_id": pid, "owner_id": "o", "workflow_id": pid, "workflow_revision": 1,
               "content_hash": "a" * 64, "created_at": NOW, "updated_at": NOW, "current_node_key": "n", "hint_level": 0, "revealed": False,
               "state_version": 1, "status": "ACTIVE", "synthetic": True, "transitions_used": 0}
    assert PreviewItem.model_validate(preview).hint_level == 0
    for bad in ({"hint_level": 6}, {"status": "PAUSED"}, {"synthetic": False}, {"feedback": "x" * 12001}):
        with pytest.raises(ValidationError):
            PreviewItem.model_validate({**preview, **bad})
    receipt = {"PK": "OWNER#o", "SK": "CMD#CREATE#k", "owner_id": "o", "operation": "CREATE", "idempotency_key": "k", "request_hash": "h",
               "created_at": NOW}
    assert CommandItem.model_validate(receipt)
    with pytest.raises(ValidationError):
        CommandItem.model_validate({**receipt, "SK": "CMD#PUBLISH#k"})
