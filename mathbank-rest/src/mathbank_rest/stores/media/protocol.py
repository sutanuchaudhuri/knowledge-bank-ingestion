"""The attempt-media store contract (requirement 71 §2.2, requirement 70 C4).

``actor`` is the dict from ``routers.fluid.staff_or_student``: ``{"role": "STUDENT"|"ADMIN", "student_id": str|None, ...}``.
A student reaches only their own submissions; any other id is ``MediaError(404, "SUBMISSION_NOT_FOUND")``. Methods whose
name starts with get_/list_ are reads (``frozen`` mode keeps serving them). Snapshots are plain dicts (JSON-ready) and never
contain an object key, a bucket or ``machine_output``.
"""
from __future__ import annotations

from typing import Any, Protocol

Actor = dict
Snapshot = dict


class MediaStore(Protocol):
    backend: str

    # ---- reads
    def list_submissions(self, actor: Actor, limit: int, offset: int) -> dict: ...
    def get_submission(self, sid: Any, actor: Actor) -> Snapshot: ...
    def get_submission_head(self, sid: Any, actor: Actor, expected: int | None = None) -> dict:
        """Ownership and optional ``transcription_version`` check (409 TRANSCRIPTION_VERSION_CONFLICT)."""
    def list_events(self, sid: Any, actor: Actor, after: int) -> list[dict]: ...
    def get_asset(self, sid: Any, aid: Any, actor: Actor) -> dict:
        """Asset row including its object key (server side only): 404 ASSET_NOT_FOUND, 410 RAW_MEDIA_PURGED."""
    def get_approved_steps(self, aid: Any, actor: Actor) -> dict: ...
    def get_approved_assessment(self, aid: Any, step_id: Any, actor: Actor) -> dict: ...
    def get_canonical_context(self, problem_id: Any) -> dict:
        """Published solution steps, dependencies and statement of a problem, for the alignment stage."""

    # ---- commands
    def create_submission(self, actor: Actor, problem_ref: str) -> Snapshot: ...
    def add_asset(self, sid: Any, actor: Actor, expected: int, info: dict, stored: dict) -> dict:
        """Register an uploaded object: bumps ``transcription_version``; 422 ASSET_COUNT_LIMIT at 10 originals."""
    def begin_processing(self, sid: Any, actor: Actor, expected: int, analysis: bool = False) -> Snapshot: ...
    def add_keyframe(self, sid: Any, actor: Actor, expected: int, info: dict, stored: dict, parent: str, timestamp: int) -> dict: ...
    def record_progress(self, sid: Any, actor: Actor, expected: int, payload: dict) -> None: ...
    def record_failure(self, sid: Any, actor: Actor, expected: int, code: str) -> None: ...
    def save_transcript(self, sid: Any, actor: Actor, transcript: Any, *, machine: Any = None, profile: str | None = None) -> Snapshot: ...
    def approve(self, sid: Any, actor: Actor, expected: int) -> dict:
        """Idempotent per (submission, transcription_version); records the learner attempt in the same step."""
    def save_assessments(self, sid: Any, actor: Actor, expected: int, assessments: list, source: str = "AI") -> Snapshot: ...
    def purge_asset(self, sid: Any, aid: Any, actor: Actor) -> dict: ...
    def withdraw_submission(self, sid: Any, actor: Actor) -> dict:
        """AMD-E01: delete a submission, its objects and its pointers; the learner attempt is kept."""
