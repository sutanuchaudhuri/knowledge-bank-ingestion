"""WP7: with the default flag the live routes still run today's SQL, unchanged: the PostgreSQL live store calls ``live_runtime`` /
``authoring`` inside one ``engine.begin()`` per request. No database is used: the engine and the SQL modules are replaced by recorders.

The operations only the DynamoDB design adds answer 501 on this backend; the HTTP error mapping of rejected commands is the same."""
from __future__ import annotations

import contextlib

import pytest
from fastapi.testclient import TestClient

from mathbank_rest import authoring, live_runtime, stores
from mathbank_rest.config import settings
from mathbank_rest.main import app
from mathbank_rest.stores.errors import StoreNotImplemented
from mathbank_rest.stores.live import postgres as pg

ADMIN = {"X-Admin-Api-Key": "pg-key", "X-Actor-Id": "alice"}


class Engine:
    def __init__(self):
        self.opened = 0

    @contextlib.contextmanager
    def begin(self):
        self.opened += 1
        yield "CONN"

    connect = begin


@pytest.fixture()
def engine(monkeypatch):
    e = Engine()
    monkeypatch.setattr(pg, "engine", e)
    monkeypatch.setattr(settings, "admin_api_key", "pg-key")
    assert settings.live_store == "postgres"
    return e


def test_every_call_runs_in_one_transaction_and_passes_the_arguments_through(engine, monkeypatch):
    seen = []
    monkeypatch.setattr(live_runtime, "execute_command", lambda conn, *a: seen.append((conn, a)) or {"status": "ACCEPTED"})
    monkeypatch.setattr(authoring, "approve_plan", lambda conn, pid: {"plan_id": pid, "conn": conn})
    store = stores.get_store("live")
    assert store.backend == "postgres"
    assert store.execute_command("s", "START", "INSTRUCTOR", "instructor:a", "c1", 3, {"x": 1}, "corr") == {"status": "ACCEPTED"}
    assert seen == [("CONN", ("s", "START", "INSTRUCTOR", "instructor:a", "c1", 3, {"x": 1}, "corr"))]
    assert store.approve_plan("p1", "actor") == {"plan_id": "p1", "conn": "CONN"} and engine.opened == 2
    assert store.get_staff_access("s", "instructor:anyone") is None                      # no per-session staff scoping on PostgreSQL


def test_the_routes_call_the_store_and_map_a_rejection_like_before(engine, monkeypatch):
    monkeypatch.setattr(live_runtime, "list_sessions", lambda conn, limit: [{"session_id": "s1", "limit": limit}])
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get("/v1/live/sessions", headers=ADMIN, params={"limit": 7}).json() == {"items": [{"session_id": "s1", "limit": 7}]}
    rejected = {"status": "REJECTED", "error": {"code": "STALE_VERSION", "message": "m", "http_status": 409}}
    monkeypatch.setattr(live_runtime, "execute_command", lambda *a: rejected)
    r = c.post("/v1/live/sessions/s1/pause", headers=ADMIN, json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "STALE_VERSION"

    def boom(conn, sid):
        raise live_runtime.LiveError(404, "SESSION_NOT_FOUND", "live session not found")

    monkeypatch.setattr(live_runtime, "get_session", boom)
    r = c.get("/v1/live/sessions/s1/time", headers=ADMIN)
    assert r.status_code == 404 and r.json()["detail"] == {"code": "SESSION_NOT_FOUND", "message": "live session not found"}


def test_what_only_dynamodb_offers_is_a_501_here(engine):
    c = TestClient(app, raise_server_exceptions=False)
    for path in ("/v1/live/sessions/s1/takeovers", "/v1/live/sessions/s1/activities", "/v1/admin/live/sessions",
                 "/v1/admin/live/sessions/s1/commands"):
        r = c.get(path, headers=ADMIN)
        assert r.status_code == 501 and r.json()["detail"] == "store_not_implemented", path
    store = stores.get_store("live")
    for call in (lambda: store.update_plan("p", {}), lambda: store.delete_plan("p"), lambda: store.update_plan_topics("p", [], 2)):
        with pytest.raises(StoreNotImplemented):
            call()


def test_the_aggregate_of_another_session_is_a_404_on_postgres_too(monkeypatch):
    class Conn:
        def execute(self, *_a, **_k):
            class R:
                def first(self):
                    return None
            return R()

    class E(Engine):
        @contextlib.contextmanager
        def begin(self):
            yield Conn()

    monkeypatch.setattr(pg, "engine", E())
    with pytest.raises(live_runtime.LiveError) as e:
        stores.get_store("live").get_activity_aggregate("s1", "i1")
    assert (e.value.status_code, e.value.code) == (404, "ACTIVITY_NOT_FOUND")
