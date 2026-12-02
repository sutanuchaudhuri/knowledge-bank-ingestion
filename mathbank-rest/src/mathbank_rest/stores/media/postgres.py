"""Attempt media on PostgreSQL: today's SQL, moved out of ``routers/attempt_media`` verbatim (requirement 71 WP8).

Each method is one ``engine.begin()`` transaction over the helpers in ``mathbank_rest.attempt_media``. Behaviour is unchanged.
"""
from __future__ import annotations

from sqlalchemy import text

from mathbank_rest import attempt_media as runtime
from mathbank_rest.db.postgres import engine
from mathbank_rest.stores.media.errors import MediaError


def _run(fn, *args, **kwargs):
    with engine.begin() as conn:
        return fn(conn, *args, **kwargs)


def _store_asset(conn, sid, info, stored, *, role="ORIGINAL", parent=None, timestamp=None):
    params = {**stored, **info, "id": str(sid), "role": role, "parent": parent, "timestamp": timestamp}
    return dict(
        conn.execute(
            text(
                "INSERT INTO attempt_media.media_asset(submission_id,role,parent_asset_id,asset_type,"
                "object_key,mime_type,sha256,size_bytes,page_count,duration_ms,timestamp_ms) "
                "VALUES (:id,:role,:parent,:asset_type,:object_key,:mime_type,:sha256,:size_bytes,"
                ":page_count,:duration_ms,:timestamp) RETURNING *"
            ),
            params,
        ).mappings().one()
    )


def _asset(conn, sid, aid, actor):
    runtime.submission(conn, sid, actor)
    asset = conn.execute(
        text("SELECT * FROM attempt_media.media_asset WHERE submission_id=:id AND media_asset_id=:asset"),
        {"id": str(sid), "asset": str(aid)},
    ).mappings().first()
    if not asset:
        raise MediaError(404, "ASSET_NOT_FOUND")
    if asset["purged_at"]:
        raise MediaError(410, "RAW_MEDIA_PURGED")
    return dict(asset)


def _approved(conn, aid, actor):
    row = conn.execute(
        text("SELECT * FROM attempt_media.approval WHERE learner_attempt_id=:id"), {"id": str(aid)}
    ).mappings().first()
    if not row:
        raise MediaError(404, "APPROVED_ATTEMPT_NOT_FOUND")
    runtime.submission(conn, row["submission_id"], actor)
    return dict(row)


class PostgresMediaStore:
    backend = "postgres"

    # ---- reads
    def list_submissions(self, actor, limit, offset):
        def op(conn):
            rows = conn.execute(
                text(
                    "SELECT s.submission_id,s.problem_id,s.status,s.transcription_version,s.approved_version,"
                    "p.canonical_code,s.created_at FROM attempt_media.submission s "
                    "JOIN core.problem p USING(problem_id) WHERE (:admin OR s.student_id=CAST(:student AS uuid)) "
                    "ORDER BY s.created_at DESC,s.submission_id LIMIT :n OFFSET :o"
                ),
                {"admin": actor["role"] == "ADMIN", "student": actor["student_id"], "n": limit + 1, "o": offset},
            ).mappings().all()
            return {"items": [dict(r) for r in rows[:limit]], "has_more": len(rows) > limit}

        return _run(op)

    def get_submission(self, sid, actor):
        return _run(runtime.snapshot, sid, actor)

    def get_submission_head(self, sid, actor, expected=None):
        return _run(runtime.submission, sid, actor, expected=expected)

    def list_events(self, sid, actor, after):
        return _run(runtime.events, sid, actor, after)

    def get_asset(self, sid, aid, actor):
        return _run(_asset, sid, aid, actor)

    def get_approved_steps(self, aid, actor):
        def op(conn):
            approval = _approved(conn, aid, actor)
            steps = [
                dict(r)
                for r in conn.execute(
                    text("SELECT * FROM attempt_media.approved_step WHERE learner_attempt_id=:id ORDER BY ordinal"),
                    {"id": str(aid)},
                ).mappings()
            ]
            return {"approval": approval, "steps": steps}

        return _run(op)

    def get_approved_assessment(self, aid, step_id, actor):
        def op(conn):
            approval = _approved(conn, aid, actor)
            row = conn.execute(
                text(
                    "SELECT * FROM attempt_media.step_assessment WHERE submission_id=:id "
                    "AND approved_version=:v AND step_id=:step ORDER BY assessment_version DESC LIMIT 1"
                ),
                {"id": str(approval["submission_id"]), "v": approval["approved_version"], "step": str(step_id)},
            ).mappings().first()
            if not row:
                raise MediaError(404, "ASSESSMENT_NOT_AVAILABLE")
            return dict(row)

        return _run(op)

    def get_canonical_context(self, problem_id):
        with engine.connect() as conn:
            steps = [
                dict(r)
                for r in conn.execute(
                    text(
                        "SELECT solution_step_id,step_text,step_type,concept_node_id,skill_node_id "
                        "FROM pedagogy.solution_step WHERE problem_id=:problem AND publication_status='PUBLISHED' "
                        "ORDER BY global_step_index LIMIT 100"
                    ),
                    {"problem": str(problem_id)},
                ).mappings()
            ]
            statement = conn.execute(
                text("SELECT statement_text FROM core.problem WHERE problem_id=:problem"), {"problem": str(problem_id)}
            ).scalar_one()
            dependencies = [
                dict(r)
                for r in conn.execute(
                    text(
                        "SELECT d.from_step_id,d.to_step_id,d.relationship_type,d.logical_dependency "
                        "FROM pedagogy.solution_step_dependency d JOIN pedagogy.solution_step s "
                        "ON s.solution_step_id=d.to_step_id WHERE s.problem_id=:problem "
                        "AND d.review_status='REVIEWED' AND s.publication_status='PUBLISHED'"
                    ),
                    {"problem": str(problem_id)},
                ).mappings()
            ]
        return {"statement": statement, "steps": steps, "dependencies": dependencies}

    # ---- commands
    def create_submission(self, actor, problem_ref):
        def op(conn):
            problem = conn.execute(
                text("SELECT problem_id FROM core.problem WHERE canonical_code=:ref OR problem_id::text=:ref"),
                {"ref": problem_ref},
            ).scalar()
            if not problem:
                raise MediaError(404, "PROBLEM_NOT_FOUND")
            sid = conn.execute(
                text("INSERT INTO attempt_media.submission(student_id,problem_id) VALUES (:student,:problem) RETURNING submission_id"),
                {"student": actor["student_id"], "problem": problem},
            ).scalar_one()
            return runtime.snapshot(conn, sid, actor)

        return _run(op)

    def add_asset(self, sid, actor, expected, info, stored):
        def op(conn):
            row = runtime.submission(conn, sid, actor, lock=True, expected=expected)
            count = conn.execute(
                text(
                    "SELECT count(*) FROM attempt_media.media_asset WHERE submission_id=:id AND role='ORIGINAL' "
                    "AND purged_at IS NULL"
                ),
                {"id": str(sid)},
            ).scalar_one()
            if count >= 10:
                raise MediaError(422, "ASSET_COUNT_LIMIT")
            asset = _store_asset(conn, sid, info, stored)
            conn.execute(
                text("UPDATE attempt_media.submission SET transcription_version=transcription_version+1 WHERE submission_id=:id"),
                {"id": str(sid)},
            )
            row["transcription_version"] += 1
            runtime.set_status(conn, row, "MEDIA_NORMALIZED", "attempt.upload.accepted",
                               {"media_asset_id": str(asset["media_asset_id"])})
            return {"media_asset_id": asset["media_asset_id"], "transcription_version": row["transcription_version"]}

        return _run(op)

    def begin_processing(self, sid, actor, expected, analysis=False):
        def op(conn):
            row = runtime.submission(conn, sid, actor, lock=True, expected=expected)
            if analysis:
                runtime.ensure_approved(conn, row)
            if row["status"] in ("TRANSCRIBING", "ALIGNING", "CRITIQUING"):
                raise MediaError(409, "PROCESSING_ALREADY_RUNNING")
            runtime.set_status(conn, row, "ALIGNING" if analysis else "TRANSCRIBING",
                               "attempt.analysis.started" if analysis else "attempt.transcription.started")
            return runtime.snapshot(conn, sid, actor)

        return _run(op)

    def add_keyframe(self, sid, actor, expected, info, stored, parent, timestamp):
        def op(conn):
            runtime.submission(conn, sid, actor, lock=True, expected=expected)
            return _store_asset(conn, sid, info, stored, role="KEYFRAME", parent=parent, timestamp=timestamp)

        return _run(op)

    def record_progress(self, sid, actor, expected, payload):
        def op(conn):
            row = runtime.submission(conn, sid, actor, lock=True, expected=expected)
            runtime.event(conn, row, "attempt.transcription.progress", payload)

        _run(op)

    def record_failure(self, sid, actor, expected, code):
        def op(conn):
            row = runtime.submission(conn, sid, actor, lock=True)
            if row["transcription_version"] == expected:
                conn.execute(
                    text("UPDATE attempt_media.submission SET status='FAILED',error_code=:code WHERE submission_id=:id"),
                    {"id": str(sid), "code": code},
                )
                runtime.event(conn, row, "attempt.processing.failed", {"code": code})

        _run(op)

    def save_transcript(self, sid, actor, transcript, *, machine=None, profile=None):
        return _run(runtime.save_transcript, sid, actor, transcript, machine=machine, profile=profile)

    def approve(self, sid, actor, expected):
        return _run(runtime.approve, sid, actor, expected)

    def save_assessments(self, sid, actor, expected, assessments, source="AI"):
        return _run(runtime.save_assessments, sid, actor, expected, assessments, source=source)

    def purge_asset(self, sid, aid, actor):
        from mathbank_rest import object_store

        # Lock prevents a simultaneous approval or processing commit from using purged evidence.
        def op(conn):
            row = runtime.submission(conn, sid, actor, lock=True)
            asset = _asset(conn, sid, aid, actor)
            if row["status"] in ("TRANSCRIBING", "ALIGNING", "CRITIQUING"):
                raise MediaError(409, "WAIT_FOR_PROCESSING_BEFORE_PURGE")
            descendants = [
                dict(r)
                for r in conn.execute(
                    text(
                        "SELECT media_asset_id,object_key FROM attempt_media.media_asset "
                        "WHERE submission_id=:id AND (media_asset_id=:asset OR parent_asset_id=:asset) "
                        "AND purged_at IS NULL"
                    ),
                    {"id": str(sid), "asset": str(aid)},
                ).mappings()
            ]
            for item in descendants:
                object_store.delete_object(item["object_key"])
                conn.execute(
                    text("UPDATE attempt_media.media_asset SET purged_at=now() WHERE media_asset_id=:asset"),
                    {"asset": item["media_asset_id"]},
                )
            runtime.event(conn, row, "attempt.media.purged", {"media_asset_id": str(asset["media_asset_id"])})
            return {"purged": True, "approved_attempt_preserved": True}

        return _run(op)

    def withdraw_submission(self, sid, actor):
        raise MediaError(501, "WITHDRAW_REQUIRES_DYNAMODB_MEDIA_STORE")
