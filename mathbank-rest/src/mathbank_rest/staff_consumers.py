"""Lambda-style DynamoDB Stream consumers of the C5 tables (requirement 70 C5 section 5, requirement 71 WP9).

Same conventions as ``learner_consumers`` (Lambda signature, ``batchItemFailures``, raw or deserialised stream images):

* ``sessions_purge_handler``   ``mb-agent-sessions-purge``: a REMOVE of a SESSION (ADK ``delete_session``, TTL, erasure) deletes the
                               session's EVENT items and their S3 objects (the store deletes a bounded first page itself).
* ``socratic_integrity_handler`` ``mb-socratic-integrity``: STRATEGY, REVISION, COMMAND, PREVIEW_EVENT, PREVIEW_IDEMP and STRATEGY_REVIEW
                               are immutable; any MODIFY/REMOVE except a TTL expiry raises an alarm (the trigger it replaces).
* ``audit_tamper_handler``     ``mb-audit-tamper``: ``mb-audit`` is append-only; any MODIFY/REMOVE except a TTL expiry is an alarm.
                               (Erasure removals by the dedicated role are recorded by the erasure worker as ``ERASURE_APPLIED``.)
"""
from __future__ import annotations

import logging
from typing import Any

from mathbank_rest import stores
from mathbank_rest.learner_consumers import StreamRecord, _run_batch, emit_metric

LOG = logging.getLogger(__name__)

SOCRATIC_IMMUTABLE = frozenset({"STRATEGY", "REVISION", "COMMAND", "PREVIEW_EVENT", "PREVIEW_IDEMP", "STRATEGY_REVIEW"})
SOCRATIC_METRIC = "SocraticImmutableViolation"
AUDIT_METRIC = "AuditTamper"


def _sessions(store: Any = None) -> Any:
    return store or stores.get_store("agent_sessions")


def sessions_purge_handler(event: dict, context: Any = None, *, store: Any = None) -> dict:
    def apply(rec: StreamRecord) -> None:
        old = rec.old or {}
        if rec.eventName != "REMOVE" or old.get("type") != "SESSION":
            return
        deleted = _sessions(store).purge_events(old["app_name"], old["user_id"], old["session_id"])
        LOG.info("purged %s events of session %s", deleted, old["session_id"])

    return _run_batch(event, apply)


def _alarm(metric: str, rec: StreamRecord, what: str) -> None:
    LOG.error("%s: %s %s", metric, rec.eventName, what)
    emit_metric(metric)


def socratic_integrity_handler(event: dict, context: Any = None, *, store: Any = None) -> dict:
    violations: list[str] = []

    def apply(rec: StreamRecord) -> None:
        old = rec.old or {}
        if rec.eventName == "INSERT" or rec.by_ttl or old.get("type") not in SOCRATIC_IMMUTABLE:
            return
        what = f"{old['type']} {old.get('PK')} {old.get('SK')}"
        violations.append(what)
        _alarm(SOCRATIC_METRIC, rec, what)

    out = _run_batch(event, apply)
    return {**out, "violations": violations}


def audit_tamper_handler(event: dict, context: Any = None, *, store: Any = None) -> dict:
    violations: list[str] = []

    def apply(rec: StreamRecord) -> None:
        if rec.eventName == "INSERT" or rec.by_ttl:
            return
        old = rec.old or {}
        what = f"{old.get('PK')} {old.get('SK')}"
        violations.append(what)
        _alarm(AUDIT_METRIC, rec, what)

    out = _run_batch(event, apply)
    return {**out, "violations": violations}
