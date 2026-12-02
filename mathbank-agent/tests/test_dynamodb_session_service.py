"""``DynamoDBSessionService`` against moto and the real ADK 2.11 classes (requirement 71 WP9).

Needs mathbank-rest and moto next to ADK (``pip install -e ../mathbank-rest 'moto[dynamodb,s3]'``); skipped otherwise. No AWS, no
PostgreSQL. The persistence rules themselves are tested in ``mathbank-rest/tests/stores/test_wp9_agent_sessions.py``; this file
proves the ADK contract: ``create/get/list/append/delete``, ordering, state merge, ``temp:`` trimming, stale-session detection and the
errors ADK expects.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REST_SRC = Path(__file__).resolve().parents[2] / "mathbank-rest" / "src"
if REST_SRC.is_dir() and str(REST_SRC) not in sys.path:
    sys.path.append(str(REST_SRC))

pytest.importorskip("moto")
pytest.importorskip("mathbank_rest.stores.agent_sessions.dynamodb")

from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.errors.session_not_found_error import SessionNotFoundError
from google.adk.events import Event, EventActions
from google.adk.sessions.base_session_service import GetSessionConfig
from google.genai import types
from mathbank_rest.config import settings
from mathbank_rest.stores import ddb

from dynamodb_session_service import DynamoDBSessionService, merge_state

APP, USER = "mathbank_tutor", "student-1"


@pytest.fixture()
def service(monkeypatch):
    from moto import mock_aws

    for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                       "AWS_DEFAULT_REGION": "us-east-2"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    for key, value in (("ddb_env", "ut"), ("ddb_region", "us-east-2"), ("ddb_endpoint_url", ""), ("data_bucket", "")):
        monkeypatch.setattr(settings, key, value)
    ddb.reset_clients()
    with mock_aws():
        client = ddb.client("dynamodb")
        client.create_table(
            TableName="mb-agent-sessions-ut",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[
                {"IndexName": "GSI1", "KeySchema": [{"AttributeName": "GSI1PK", "KeyType": "HASH"}, {"AttributeName": "GSI1SK", "KeyType": "RANGE"}],
                 "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["update_time", "create_time", "event_count",
                                                                                   "first_user_text", "linked_student_id"]}},
                {"IndexName": "GSI2", "KeySchema": [{"AttributeName": "GSI2PK", "KeyType": "HASH"}, {"AttributeName": "GSI2SK", "KeyType": "RANGE"}],
                 "Projection": {"ProjectionType": "KEYS_ONLY"}}],
            BillingMode="PAY_PER_REQUEST")
        ddb.client("s3").create_bucket(Bucket=ddb.data_bucket(), CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
        yield DynamoDBSessionService()
    ddb.reset_clients()


def message(text: str, *, author: str = "user", ts: float, delta: dict | None = None, partial: bool = False) -> Event:
    return Event(author=author, timestamp=ts, partial=partial, invocation_id="inv-1",
                 content=types.Content(role="user" if author == "user" else "model", parts=[types.Part(text=text)]),
                 actions=EventActions(state_delta=delta or {}))


def texts(session) -> list[str]:
    return [e.content.parts[0].text for e in session.events]


@pytest.mark.asyncio
async def test_create_returns_a_session_with_merged_state_and_a_marker(service):
    session = await service.create_session(app_name=APP, user_id=USER, state={"topic": "geometry", "app:theme": "dark", "user:lang": "en",
                                                                                "temp:scratch": 1})
    assert session.id and session.app_name == APP and session.user_id == USER and session.events == []
    assert session.state == {"topic": "geometry", "app:theme": "dark", "user:lang": "en"}      # temp: is never kept
    assert session._storage_update_marker == "v1" and session.last_update_time > 0
    assert await service.get_user_state(app_name=APP, user_id=USER) == {"lang": "en"}
    other = await service.create_session(app_name=APP, user_id=USER, state={"user:level": 3})
    assert other.state == {"app:theme": "dark", "user:lang": "en", "user:level": 3}             # shared scopes merge into every session


@pytest.mark.asyncio
async def test_a_client_provided_id_cannot_be_reused(service):
    await service.create_session(app_name=APP, user_id=USER, session_id="s-fixed")
    with pytest.raises(AlreadyExistsError):
        await service.create_session(app_name=APP, user_id=USER, session_id="s-fixed")


@pytest.mark.asyncio
async def test_append_get_ordering_state_merge_and_temp_trimming(service):
    session = await service.create_session(app_name=APP, user_id=USER, session_id="s1", state={"n": 0})
    await service.append_event(session, message("hello", ts=100.5, delta={"n": 1, "app:turns": 1, "user:seen": True, "temp:tmp": "x"}))
    assert session.state["temp:tmp"] == "x"                                # visible in memory for the invocation
    await service.append_event(session, message("later", author=APP, ts=102.5, delta={"n": 2}))
    await service.append_event(session, message("between", author=APP, ts=101.5))       # older timestamp: ordered by time on read
    await service.append_event(session, message("typing...", author=APP, ts=103.5, partial=True))   # partial: never stored
    assert session._storage_update_marker == "v4" and texts(session) == ["hello", "later", "between"]

    loaded = await service.get_session(app_name=APP, user_id=USER, session_id="s1")
    assert texts(loaded) == ["hello", "between", "later"]
    assert loaded.state == {"n": 2, "app:turns": 1, "user:seen": True}      # temp: gone, scopes merged
    assert loaded.last_update_time == 101.5                                  # the last write's event time, as ADK does
    assert loaded.events[0].content.parts[0].text == "hello" and loaded.events[0].invocation_id == "inv-1"
    assert (await service.get_user_state(app_name=APP, user_id=USER)) == {"seen": True}


@pytest.mark.asyncio
async def test_get_session_config_limits_and_missing_sessions(service):
    session = await service.create_session(app_name=APP, user_id=USER, session_id="s1")
    for i in range(1, 6):
        await service.append_event(session, message(f"m{i}", ts=100.0 + i))
    config = lambda **kw: GetSessionConfig(**kw)
    assert texts(await service.get_session(app_name=APP, user_id=USER, session_id="s1", config=config(num_recent_events=2))) == ["m4", "m5"]
    assert (await service.get_session(app_name=APP, user_id=USER, session_id="s1", config=config(num_recent_events=0))).events == []
    assert texts(await service.get_session(app_name=APP, user_id=USER, session_id="s1", config=config(after_timestamp=103.0))) == [
        "m3", "m4", "m5"]
    assert await service.get_session(app_name=APP, user_id=USER, session_id="missing") is None
    with pytest.raises(ValueError):
        config(num_recent_events=-1)


@pytest.mark.asyncio
async def test_a_second_writer_with_an_old_copy_gets_a_stale_session_error(service):
    first = await service.create_session(app_name=APP, user_id=USER, session_id="s1")
    second = await service.get_session(app_name=APP, user_id=USER, session_id="s1")
    await service.append_event(first, message("one", ts=100.0, delta={"won": True}))
    with pytest.raises(StaleSessionError):
        await service.append_event(second, message("two", ts=101.0, delta={"lost": True}))
    reloaded = await service.get_session(app_name=APP, user_id=USER, session_id="s1")
    assert texts(reloaded) == ["one"] and "lost" not in reloaded.state
    await service.append_event(reloaded, message("two", ts=101.0))                  # a reloaded copy can append
    assert texts(await service.get_session(app_name=APP, user_id=USER, session_id="s1")) == ["one", "two"]


@pytest.mark.asyncio
async def test_appending_to_a_deleted_session_is_session_not_found(service):
    session = await service.create_session(app_name=APP, user_id=USER, session_id="s1")
    await service.append_event(session, message("hi", ts=100.0))
    await service.delete_session(app_name=APP, user_id=USER, session_id="s1")
    assert await service.get_session(app_name=APP, user_id=USER, session_id="s1") is None
    with pytest.raises(SessionNotFoundError):
        await service.append_event(session, message("ghost", ts=101.0))
    await service.delete_session(app_name=APP, user_id=USER, session_id="s1")           # a missing session is a no-op
    again = await service.create_session(app_name=APP, user_id=USER, session_id="s1")   # the id is reusable, with no old events
    assert again.events == [] and (await service.get_session(app_name=APP, user_id=USER, session_id="s1")).events == []


@pytest.mark.asyncio
async def test_list_sessions_is_ordered_by_last_update_and_has_no_events(service):
    older = await service.create_session(app_name=APP, user_id=USER, session_id="a", state={"user:x": 1})
    await service.create_session(app_name=APP, user_id=USER, session_id="b")
    await service.create_session(app_name=APP, user_id="student-2", session_id="c")
    await service.append_event(older, message("bump", ts=4_000_000_000.0))               # "a" is now the most recently active
    mine = await service.list_sessions(app_name=APP, user_id=USER)
    assert [s.id for s in mine.sessions] == ["b", "a"] and all(s.events == [] for s in mine.sessions)
    assert mine.sessions[0].state == {"user:x": 1}
    everyone = await service.list_sessions(app_name=APP)
    assert {s.id for s in everyone.sessions} == {"a", "b", "c"} and everyone.sessions[-1].id == "a"
    assert next(s for s in everyone.sessions if s.user_id == "student-2").state == {}


@pytest.mark.asyncio
async def test_the_runner_style_get_append_loop_keeps_working_across_service_instances(service):
    session = await service.create_session(app_name=APP, user_id=USER, session_id="s1")
    await service.append_event(session, message("q1", ts=100.0))
    fresh = DynamoDBSessionService()                                                     # a new process: state only in DynamoDB
    loaded = await fresh.get_session(app_name=APP, user_id=USER, session_id="s1")
    await fresh.append_event(loaded, message("a1", author=APP, ts=101.0))
    await service.close()
    assert texts(await service.get_session(app_name=APP, user_id=USER, session_id="s1")) == ["q1", "a1"]


def test_merge_state_prefixes_scopes():
    assert merge_state({"a": 1}, {"u": 2}, {"s": 3}) == {"s": 3, "app:a": 1, "user:u": 2}
