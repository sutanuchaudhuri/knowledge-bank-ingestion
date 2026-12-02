"""Shared fixtures for the WP7 live tests: a moto ``mb-live-ut`` table shaped like the real one (GSI1/GSI2 with the production
INCLUDE projections), a store wired through the flag, and small helpers. Nothing touches PostgreSQL or AWS."""
from __future__ import annotations

import uuid

import pytest

from mathbank_rest import stores
from mathbank_rest.config import settings
from mathbank_rest.stores import ddb as toolkit

# mathbank-db/aws/dynamo/specs/live.py GSI1_INCLUDE / GSI2_INCLUDE: a typed query through a GSI would fail on the real table
# exactly like it does here, so list paths must read keys and BatchGet the items.
GSI1_INCLUDE = ["type", "title", "status", "created_at", "joined_at", "submitted_at", "live_session_id", "plan_id", "version", "role"]
GSI2_INCLUDE = ["type", "title", "status", "lifecycle", "persistence", "widget_type", "owner_actor_id", "join_code", "created_at",
                "updated_at", "plan_key", "version"]

ALICE = "instructor:alice"
BOB = "instructor:bob"
SERVICE = "instructor:admin"


@pytest.fixture()
def live_table(ddb, monkeypatch):
    """moto ``mb-live-ut`` next to the learner/exam tables, with ``LIVE_STORE=dynamodb``."""
    ddb.create_table(
        TableName="mb-live-ut",
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[
            {"IndexName": g, "KeySchema": [{"AttributeName": f"{g}PK", "KeyType": "HASH"}, {"AttributeName": f"{g}SK", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": inc}}
            for g, inc in (("GSI1", GSI1_INCLUDE), ("GSI2", GSI2_INCLUDE))],
        BillingMode="PAY_PER_REQUEST")
    monkeypatch.setattr(settings, "live_store", "dynamodb")
    return ddb


@pytest.fixture()
def store(live_table):
    return stores.get_store("live")


def race_once(monkeypatch, module, name, competitor):
    """Deterministic interleaving: the first call of ``module.name`` runs ``competitor()`` first (a rival writer winning the race), then
    the real call. moto is not thread-safe enough for real threads, and this pins down exactly the lost-race path."""
    real, fired = getattr(module, name), []

    def wrapper(*args, **kwargs):
        if not fired:
            fired.append(1)
            competitor()
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return fired


def student() -> str:
    return str(uuid.uuid4())


def cmd(store, sid, command, actor=ALICE, *, payload=None, version=None, ccid=None, actor_type="INSTRUCTOR"):
    return store.execute_command(sid, command, actor_type, actor, ccid or str(uuid.uuid4()), version, payload or {})


def started(store, title="Class", topics=None, actor=ALICE) -> str:
    """A STARTED session: returns its id."""
    s = store.create_session({"title": title, "topics": topics or [{"title": "One", "planned_seconds": 300},
                                                                    {"title": "Two", "planned_seconds": 300, "required": False}]}, actor)
    assert cmd(store, s["session_id"], "START", actor)["status"] == "ACCEPTED"
    return s["session_id"]


def join(store, sid) -> tuple[str, str]:
    """A student joins; returns (student_id, participant_id)."""
    st = student()
    out = store.join_session(store.get_snapshot(sid)["join_code"], st, "Ada")
    return st, out["participant_id"]


def items(sid: str, prefix: str = "") -> list[dict]:
    """Raw items of a session partition (test inspection)."""
    from mathbank_rest.stores.live import core

    return core.partition(f"SESSION#{sid}", prefix or None)


def poll(prompt="Which?", correct="B", **extra) -> dict:
    return {"activity_type": "LIVE_POLL", "prompt": prompt,
            "options": [{"key": "A", "label": "one"}, {"key": "B", "label": "two"}, {"key": "C", "label": "three"}],
            "correctness_policy": {"correct_option": correct} if correct else {}, **extra}


assert toolkit  # imported for the side effect of the shared client module
