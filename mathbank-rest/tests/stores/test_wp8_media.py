"""WP8 attempt media on DynamoDB (moto): owner scoping, version-checked commands, the processing state machine, idempotent
approval (which also records the learner outcome), assessments, purge and withdrawal.

Content (the problem and its solution steps) comes from the ``mb-content`` seed of the WP5 solve tests; media, learner and content
all run on moto, PostgreSQL is never reachable.
"""
from __future__ import annotations

import uuid

import pytest
from test_wp5_solve import CODE, PROBLEM_ID, seed_content
from wp8_support import ADMIN, info_image, new_student

from mathbank_rest.attempt_media_models import Assessment, Region, Step, Transcript
from mathbank_rest.models.manual.media import MediaAudit, MediaEvtblock, MediaSubmission
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.media.dynamodb import DynamoDBMediaStore
from mathbank_rest.stores.media.errors import MediaError

pytest_plugins = ("wp8_support",)      # moto tables, in-memory objects and the `wp8` fixture


@pytest.fixture()
def media(wp8):
    seed_content()
    return DynamoDBMediaStore()


def code_of(exc: pytest.ExceptionInfo) -> tuple[int, str]:
    return exc.value.status_code, exc.value.code


def stored(objects, body: bytes = b"png-bytes") -> dict:
    return objects.put_bytes(body, "png")


def started(media, objects, actor=None):
    actor = actor or new_student()
    snap = media.create_submission(actor, CODE)
    sid = snap["submission_id"]
    out = media.add_asset(sid, actor, snap["transcription_version"], info_image(), stored(objects))
    return actor, sid, out["media_asset_id"], out["transcription_version"]


def one_step_transcript(asset_id, version, *, region_id=None, text="x=2", machine=False):
    rid = region_id or uuid.uuid4()
    return Transcript(
        expected_version=version,
        regions=[Region(region_id=rid, media_asset_id=asset_id, page_number=1, x_norm=0.1, y_norm=0.1, width_norm=0.5, height_norm=0.1)],
        steps=[Step(ordinal=1, latex_text=text, evidence_ids=[rid])]), rid


def test_create_resolves_code_or_id_and_is_owner_scoped(media):
    alice, bob = new_student(), new_student()
    by_code = media.create_submission(alice, CODE)
    by_id = media.create_submission(alice, PROBLEM_ID)
    assert by_code["status"] == "RECEIVED" and by_code["transcription_version"] == 1 and by_code["approved_version"] == 0
    assert by_id["problem_id"] == PROBLEM_ID
    with pytest.raises(MediaError) as exc:
        media.create_submission(alice, "NO-SUCH-PROBLEM")
    assert code_of(exc) == (404, "PROBLEM_NOT_FOUND")

    sid = by_code["submission_id"]
    with pytest.raises(MediaError) as exc:
        media.get_submission(sid, bob)                                    # another student's id is simply not found
    assert code_of(exc) == (404, "SUBMISSION_NOT_FOUND")
    assert media.get_submission(sid, ADMIN)["student_id"] == alice["student_id"]
    assert media.get_submission(sid, alice)["assessment_history"] == []

    assert {r["submission_id"] for r in media.list_submissions(alice, 10, 0)["items"]} == {sid, by_id["submission_id"]}
    assert media.list_submissions(bob, 10, 0) == {"items": [], "has_more": False}
    everyone = media.list_submissions(ADMIN, 10, 0)["items"]
    assert len(everyone) == 2 and all(r["canonical_code"] == CODE for r in everyone)
    page = media.list_submissions(alice, 1, 0)
    assert len(page["items"]) == 1 and page["has_more"] is True
    assert len(media.list_submissions(alice, 1, 1)["items"]) == 1


def test_upload_is_version_checked_and_events_are_gap_free(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    assert version == 2
    with pytest.raises(MediaError) as exc:                                # the same upload replayed with the old version
        media.add_asset(sid, alice, 1, info_image(), stored(wp8))
    assert code_of(exc) == (409, "TRANSCRIPTION_VERSION_CONFLICT")
    media.add_asset(sid, alice, 2, info_image(), stored(wp8, b"second"))
    snap = media.get_submission(sid, alice)
    assert snap["status"] == "MEDIA_NORMALIZED" and snap["transcription_version"] == 3 and len(snap["assets"]) == 2
    assert [e["sequence"] for e in snap["events"]] == [1, 2]
    assert snap["assets"][0]["content_url"].endswith(f"/assets/{aid}/content")
    assert all("object_key" not in a and "bucket" not in a for a in snap["assets"])         # object keys never leave the store
    assert [e["sequence"] for e in media.list_events(sid, alice, 1)] == [2]
    with pytest.raises(MediaError):
        media.list_events(sid, new_student(), 0)


def test_the_tenth_original_is_the_last(media, wp8):
    alice = new_student()
    snap = media.create_submission(alice, CODE)
    sid, version = snap["submission_id"], 1
    for _ in range(10):
        version = media.add_asset(sid, alice, version, info_image(), stored(wp8))["transcription_version"]
    with pytest.raises(MediaError) as exc:
        media.add_asset(sid, alice, version, info_image(), stored(wp8))
    assert code_of(exc) == (422, "ASSET_COUNT_LIMIT")
    assert media.get_submission(sid, alice)["transcription_version"] == version


def test_processing_state_machine(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    view = media.begin_processing(sid, alice, version)
    assert view["status"] == "TRANSCRIBING"
    with pytest.raises(MediaError) as exc:
        media.begin_processing(sid, alice, version)
    assert code_of(exc) == (409, "PROCESSING_ALREADY_RUNNING")
    with pytest.raises(MediaError) as exc:                                # analysis needs an approved transcription first
        media.begin_processing(sid, alice, version, analysis=True)
    assert code_of(exc) == (409, "APPROVE_CURRENT_TRANSCRIPTION_FIRST")
    media.record_progress(sid, alice, version, {"lines_ready": 1})

    transcript, rid = one_step_transcript(aid, version)
    snap = media.save_transcript(sid, alice, transcript, machine=[{"asset_id": str(aid)}], profile="model-x")
    assert snap["status"] == "TRANSCRIPTION_READY" and snap["transcription_version"] == version + 1
    assert [s["latex_text"] for s in snap["steps"]] == ["x=2"] and snap["steps"][0]["evidence_ids"] == [str(rid)]
    assert snap["regions"][0]["region_id"] == str(rid) and snap["regions"][0]["transcription_version"] == version + 1
    assert [e["event_type"] for e in snap["events"]][-1] == "attempt.transcription.ready"
    assert "machine_output" not in str(snap)                              # raw provider output is never in a snapshot

    # a student edit creates the next immutable version and keeps the evidence geometry
    edited = Transcript(expected_version=version + 1, regions=None,
                        steps=[Step(ordinal=1, latex_text="x=3", evidence_ids=[rid])])
    snap = media.save_transcript(sid, alice, edited)
    assert snap["status"] == "STUDENT_REVIEWING" and snap["transcription_version"] == version + 2
    assert snap["steps"][0]["latex_text"] == "x=3" and len(snap["regions"]) == 1

    media.begin_processing(sid, alice, version + 2)
    media.record_failure(sid, alice, version + 2, "TRANSCRIPTION_UNAVAILABLE")
    failed = media.get_submission(sid, alice)
    assert failed["status"] == "FAILED" and failed["error_code"] == "TRANSCRIPTION_UNAVAILABLE"
    media.record_failure(sid, alice, 1, "STALE")                          # a stale failure changes nothing
    assert media.get_submission(sid, alice)["error_code"] == "TRANSCRIPTION_UNAVAILABLE"


def test_evidence_rules(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    transcript, rid = one_step_transcript(aid, version)
    media.save_transcript(sid, alice, transcript)
    v = version + 1

    unknown = Transcript(expected_version=v, steps=[Step(ordinal=1, latex_text="y", evidence_ids=[uuid.uuid4()])])
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, unknown)
    assert code_of(exc) == (422, "UNKNOWN_EVIDENCE")

    moved = Transcript(expected_version=v, regions=[Region(region_id=rid, media_asset_id=aid, page_number=1, x_norm=0.3, y_norm=0.1,
                                                          width_norm=0.5, height_norm=0.1)],
                       steps=[Step(ordinal=1, latex_text="y", evidence_ids=[rid])])
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, moved)
    assert code_of(exc) == (409, "EVIDENCE_IMMUTABLE_CREATE_NEW_REGION")

    off_page = Transcript(expected_version=v, regions=[Region(media_asset_id=aid, page_number=3, x_norm=0.1, y_norm=0.1,
                                                              width_norm=0.5, height_norm=0.1)],
                          steps=[Step(ordinal=1, latex_text="y", evidence_ids=[uuid.uuid4()])])
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, off_page)
    assert code_of(exc) == (422, "EVIDENCE_PAGE_INVALID")

    foreign = Transcript(expected_version=v, regions=[Region(media_asset_id=uuid.uuid4(), page_number=1, x_norm=0.1, y_norm=0.1,
                                                             width_norm=0.5, height_norm=0.1)],
                         steps=[Step(ordinal=1, latex_text="y", evidence_ids=[uuid.uuid4()])])
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, foreign)
    assert code_of(exc) == (422, "EVIDENCE_ASSET_UNAVAILABLE")

    stale = Transcript(expected_version=1, steps=[Step(ordinal=1, latex_text="y", evidence_ids=[rid])])
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, stale)
    assert code_of(exc) == (409, "TRANSCRIPTION_VERSION_CONFLICT")


def outcome_count(student_id: str) -> int:
    return len(typed.query("learner", ddb.student_pk(student_id), sk_begins="OUTCOME#", limit=50).items)


def test_approval_is_idempotent_student_only_and_records_the_attempt(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    with pytest.raises(MediaError) as exc:
        media.approve(sid, alice, version)                                # nothing to approve yet
    assert code_of(exc) == (422, "NO_STEPS_TO_APPROVE")
    transcript, _ = one_step_transcript(aid, version, text=r"\angle A = 30^\circ")
    media.save_transcript(sid, alice, transcript)
    v = version + 1
    with pytest.raises(MediaError) as exc:
        media.approve(sid, ADMIN, v)
    assert code_of(exc) == (403, "STUDENT_APPROVAL_REQUIRED")
    with pytest.raises(MediaError) as exc:
        media.approve(sid, alice, v + 5)
    assert code_of(exc) == (409, "TRANSCRIPTION_VERSION_CONFLICT")

    first = media.approve(sid, alice, v)
    again = media.approve(sid, alice, v)                                  # finalize replayed: same approval, no second attempt
    assert first == again and first["approved_version"] == 1 and first["transcription_version"] == v
    assert outcome_count(alice["student_id"]) == 1
    snap = media.get_submission(sid, alice)
    assert snap["status"] == "APPROVED" and snap["approved_version"] == 1 and len(snap["approvals"]) == 1
    outcome = typed.query("learner", ddb.student_pk(alice["student_id"]), sk_begins="OUTCOME#", limit=5).items[0]
    assert outcome.is_correct is None and outcome.source == "multimodal_approved" and outcome.submitted_answer == r"\angle A = 30^\circ"
    assert str(outcome.attempt_id) == first["learner_attempt_id"]

    steps = media.get_approved_steps(first["learner_attempt_id"], alice)
    assert steps["approval"]["approved_version"] == 1 and [s["latex_text"] for s in steps["steps"]] == [r"\angle A = 30^\circ"]
    for stranger in (new_student(),):
        with pytest.raises(MediaError) as exc:
            media.get_approved_steps(first["learner_attempt_id"], stranger)
        assert code_of(exc) == (404, "SUBMISSION_NOT_FOUND")
    with pytest.raises(MediaError) as exc:
        media.get_approved_steps(str(uuid.uuid4()), alice)
    assert code_of(exc) == (404, "APPROVED_ATTEMPT_NOT_FOUND")


def test_a_writer_that_lost_the_head_race_reloads_and_keeps_the_sequence_gap_free(media, wp8, monkeypatch):
    """moto cannot interleave real threads, so the race is replayed: the second command still holds the head it read
    before the first one committed; its transaction fails on the head version, it reloads and appends the next block."""
    alice, sid, _, version = started(media, wp8)
    stale = media._head(sid, alice)
    media.record_progress(sid, alice, version, {"lines_ready": 1})
    handed_out = iter([stale])
    original = media._head
    monkeypatch.setattr(media, "_head", lambda *a, **k: next(handed_out, None) or original(*a, **k))
    media.record_progress(sid, alice, version, {"lines_ready": 2})
    events = media.get_submission(sid, alice)["events"]
    assert [e["sequence"] for e in events] == [1, 2, 3]
    assert [e["payload"].get("lines_ready") for e in events[1:]] == [1, 2]


def approved(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    transcript, rid = one_step_transcript(aid, version)
    media.save_transcript(sid, alice, transcript)
    media.approve(sid, alice, version + 1)
    snap = media.get_submission(sid, alice)
    return alice, sid, version + 1, snap["steps"][0]["step_id"], rid


def assessment(step_id, rid, *, correctness="CORRECT", canonical="st1", why="Because."):
    return Assessment(step_id=step_id, correctness=correctness, alignment_type="MATCHES_SOLUTION_STEP",
                      canonical_solution_step_id=canonical, confidence=0.9, why=why, next_action="Continue", evidence_ids=[rid])


def test_assessments_alignment_and_instructor_override(media, wp8):
    alice, sid, v, step_id, rid = approved(media, wp8)
    snap = media.save_assessments(sid, alice, v, [assessment(step_id, rid)])
    assert snap["status"] == "READY" and snap["assessments"][0]["correctness"] == "CORRECT"
    assert snap["assessment_history"] == []                               # only staff see the history
    assert media.get_submission(sid, ADMIN)["assessment_history"][0]["source"] == "AI"
    assert snap["events"][-1]["event_type"] == "attempt.analysis.complete"

    with pytest.raises(MediaError) as exc:
        media.save_assessments(sid, alice, v, [assessment(step_id, rid, canonical="not-a-step-of-this-problem")])
    assert code_of(exc) == (422, "ALIGNMENT_OUTSIDE_PROBLEM")
    with pytest.raises(MediaError) as exc:
        media.save_assessments(sid, alice, v, [assessment(uuid.uuid4(), rid)])
    assert code_of(exc) == (422, "ASSESSMENT_STEP_INVENTORY_MISMATCH")
    with pytest.raises(MediaError) as exc:
        media.save_assessments(sid, alice, v, [assessment(step_id, uuid.uuid4())])
    assert code_of(exc) == (422, "ASSESSMENT_EVIDENCE_MISMATCH")

    override = Assessment(step_id=step_id, correctness="PARTIALLY_CORRECT", alignment_type="PARTIAL_STEP", confidence=1,
                          why="Missing justification.", next_action="Justify", evidence_ids=[rid])
    after = media.save_assessments(sid, ADMIN, v, [override], source="INSTRUCTOR")
    assert after["assessments"][0]["correctness"] == "PARTIALLY_CORRECT" and after["assessments"][0]["assessment_version"] == 2
    retry = media.save_assessments(sid, alice, v, [assessment(step_id, rid, correctness="INCORRECT")])
    assert retry["assessments"][0]["source"] == "INSTRUCTOR"              # a retry cannot overwrite the instructor decision
    audits = typed.query("media", f"AUDIT#MEDIA#{ddb.now_iso()[:4]}{ddb.now_iso()[5:7]}", limit=10).items
    assert [a.action for a in audits if isinstance(a, MediaAudit)] == ["OVERRIDE_ASSESSMENT"]

    attempt = media.get_submission(sid, alice)["approvals"][0]["learner_attempt_id"]
    latest = media.get_approved_assessment(attempt, step_id, alice)
    assert latest["correctness"] == "PARTIALLY_CORRECT"
    with pytest.raises(MediaError) as exc:
        media.get_approved_assessment(attempt, uuid.uuid4(), alice)
    assert code_of(exc) == (404, "ASSESSMENT_NOT_AVAILABLE")


def test_low_confidence_must_be_uncertain(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    rid = uuid.uuid4()
    shaky = Transcript(expected_version=version,
                       regions=[Region(region_id=rid, media_asset_id=aid, page_number=1, x_norm=0.1, y_norm=0.1, width_norm=0.5, height_norm=0.1)],
                       steps=[Step(ordinal=1, latex_text="?", confidence=0.4, evidence_ids=[rid])])
    media.save_transcript(sid, alice, shaky)
    media.approve(sid, alice, version + 1)
    step_id = media.get_submission(sid, alice)["steps"][0]["step_id"]
    with pytest.raises(MediaError) as exc:
        media.save_assessments(sid, alice, version + 1, [assessment(step_id, rid)])
    assert code_of(exc) == (422, "LOW_CONFIDENCE_REQUIRES_UNCERTAIN")
    ok = media.save_assessments(sid, alice, version + 1, [assessment(step_id, rid, correctness="UNCERTAIN")])
    assert ok["status"] == "READY"


def test_purge_deletes_bytes_and_blocks_evidence(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    key = next(iter(wp8.data))
    with pytest.raises(MediaError) as exc:
        media.purge_asset(sid, aid, new_student())
    assert code_of(exc) == (404, "SUBMISSION_NOT_FOUND")
    assert media.purge_asset(sid, aid, alice) == {"purged": True, "approved_attempt_preserved": True}
    assert key in wp8.deleted and key not in wp8.data
    with pytest.raises(MediaError) as exc:
        media.get_asset(sid, aid, alice)
    assert code_of(exc) == (410, "RAW_MEDIA_PURGED")
    with pytest.raises(MediaError) as exc:
        media.purge_asset(sid, aid, alice)
    assert code_of(exc) == (410, "RAW_MEDIA_PURGED")
    head = typed.require(MediaSubmission, ddb.student_pk(alice["student_id"]), f"SUBMISSION#{sid}")
    assert head.active_original_count == 0
    transcript, _ = one_step_transcript(aid, version)
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, transcript)
    assert code_of(exc) == (422, "EVIDENCE_ASSET_UNAVAILABLE")

    media.begin_processing(sid, alice, version)
    other_alice, other_sid, other_aid, _ = started(media, wp8, new_student())
    media.begin_processing(other_sid, other_alice, 2)
    with pytest.raises(MediaError) as exc:
        media.purge_asset(other_sid, other_aid, other_alice)
    assert code_of(exc) == (409, "WAIT_FOR_PROCESSING_BEFORE_PURGE")


def test_withdraw_removes_everything_but_keeps_the_attempt(media, wp8):
    alice, sid, v, step_id, rid = approved(media, wp8)
    media.save_assessments(sid, alice, v, [assessment(step_id, rid)])
    attempt = media.get_submission(sid, alice)["approvals"][0]["learner_attempt_id"]
    assert wp8.data
    with pytest.raises(MediaError) as exc:
        media.withdraw_submission(sid, new_student())
    assert code_of(exc) == (404, "SUBMISSION_NOT_FOUND")
    assert media.withdraw_submission(sid, alice) == {"withdrawn": True, "approved_attempt_preserved": True}
    assert not wp8.data
    for actor in (alice, ADMIN):
        with pytest.raises(MediaError) as exc:
            media.get_submission(sid, actor)
        assert code_of(exc) == (404, "SUBMISSION_NOT_FOUND")
    with pytest.raises(MediaError):
        media.get_approved_steps(attempt, alice)
    assert outcome_count(alice["student_id"]) == 1                        # approved history survives withdrawal
    assert typed.query("media", ddb.student_pk(alice["student_id"]), sk_begins=f"SUBMISSION#{sid}", limit=10).items == []
    assert media.list_submissions(alice, 10, 0)["items"] == []


def test_withdraw_refused_while_processing(media, wp8):
    alice, sid, _, version = started(media, wp8)
    media.begin_processing(sid, alice, version)
    with pytest.raises(MediaError) as exc:
        media.withdraw_submission(sid, alice)
    assert code_of(exc) == (409, "WAIT_FOR_PROCESSING_BEFORE_WITHDRAW")


def test_event_blocks_and_transcripts_are_immutable_by_construction(media, wp8):
    alice, sid, aid, version = started(media, wp8)
    transcript, _ = one_step_transcript(aid, version)
    media.save_transcript(sid, alice, transcript)
    pk = ddb.student_pk(alice["student_id"])
    blocks = typed.query(MediaEvtblock, pk, sk_begins=f"SUBMISSION#{sid}#EVT#", limit=20).items
    assert [(b.first_seq, b.last_seq) for b in blocks] == [(1, 1), (2, 2)]
    # replaying the very same version cannot overwrite it: the second writer loses and re-reads
    with pytest.raises(MediaError) as exc:
        media.save_transcript(sid, alice, transcript)
    assert code_of(exc) == (409, "TRANSCRIPTION_VERSION_CONFLICT")
