"""``agent_sessions`` store on DynamoDB (``mb-agent-sessions``), requirement 70 C5 and requirement 71 WP9.

Items (the layout of ``mathbank-db/aws/dynamo/specs/staff.py``, so migrated sessions are served unchanged):

* ``APP#<app>#USER#<user>`` / ``SESSION#<sid>``  SESSION. ``state`` is a map key -> JSON string, ``update_marker`` = ``v<version>``
  is the optimistic-concurrency marker ADK expects (``StaleSession``), ``event_count`` / ``first_user_text`` serve the list views,
  ``linked_student_id`` / ``linked_at`` the learner link. GSI1 ``APP#<app>`` / ``UPD#<iso>#<user>#<sid>`` lists a whole app by
  activity; KEYS_ONLY GSI2 ``SID#<app>#<sid>`` finds the owner of a session id.
* ``SESS#<app>#<user>#<sid>`` / ``EVT#<µs:017>#<event_id>``  EVENT, in ADK order (timestamp, then id). ``event_json`` is the exact
  ``Event.model_dump(exclude_none)``; above the offload threshold it lives in S3 (``event_json_ref``).
* ``APP#<app>`` / ``APP_STATE`` and ``APP#<app>#USER#<user>`` / ``USER_STATE``  the ``app:`` and ``user:`` state, merged in on read.
* ``META#SCHEMA`` / ``META``  ``schema=dynamodb-v1`` (readiness).

The ADK operations are JSON-in, JSON-out so this module never imports ADK (the agent's ``DynamoDBSessionService`` adapts). ``temp:``
state is never persisted (the adapter trims it). Nothing here scans; deleting a session removes the SESSION item and then the events
and their S3 objects in bounded pages (the stream purge consumer finishes any remainder).
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Any

from mathbank_rest.models.ddb.agent_sessions import AgentSessionsMeta
from mathbank_rest.models.manual.agent_sessions import (
    AppStateItem,
    EventItem,
    SessionIndexRow,
    SessionItem,
    UserStateItem,
)
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.agent_sessions.errors import (
    SessionAlreadyExists,
    SessionLinkedElsewhere,
    SessionNotFound,
    StaleSession,
)
from mathbank_rest.stores.errors import ConditionFailed, ValidationFailed

CTX = "agent_sessions"
DEFAULT_APP_NAME = "mathbank_tutor"
FIRST_TEXT_CHARS = 160
PURGE_PAGES = 5            # event pages deleted synchronously by delete_session
MAX_BODY_EVENTS = 5000     # events returned for one transcript


class _StateRace(ConditionFailed):
    """An app/user state item appeared or vanished between the read and the transaction: re-read and retry."""


# ------------------------------------------------------------------------------------------------ encoding

def _jdump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _state_map(state: dict[str, Any]) -> dict[str, str]:
    """ADK state as a map of key -> JSON string, so floats survive DynamoDB without Decimal drift."""
    if any(not isinstance(k, str) or not k for k in state):
        raise ValidationFailed("state keys must be non-empty strings")
    return {k: _jdump(v) for k, v in state.items()}


def _decode_state(raw: dict | None) -> dict[str, Any]:
    out = {}
    for k, v in (raw or {}).items():
        try:
            out[k] = json.loads(v) if isinstance(v, str) else v
        except json.JSONDecodeError:
            out[k] = v
    return out


def _micros(ts: float) -> int:
    return round(float(ts) * 1_000_000)


def _iso(ts: float) -> str:
    return ddb.encode(dt.datetime.fromtimestamp(ts, dt.UTC))


def _dt(ts: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts, dt.UTC)


def _check_ids(*ids: str) -> None:
    if any(not isinstance(i, str) or not i or "#" in i for i in ids):
        raise ValidationFailed("app, user and session ids must be non-empty and cannot contain '#'")


def _session_pk(app: str, user: str) -> str:
    return f"APP#{app}#USER#{user}"


def _events_pk(app: str, user: str, sid: str) -> str:
    return f"SESS#{app}#{user}#{sid}"


def _event_sk(ts: float, event_id: str) -> str:
    return f"EVT#{_micros(ts):017d}#{event_id}"


def _first_text(event: dict) -> str | None:
    if event.get("author") != "user":
        return None
    parts = ((event.get("content") or {}).get("parts")) or []
    text = parts[0].get("text") if parts and isinstance(parts[0], dict) else None
    return text[:FIRST_TEXT_CHARS] if isinstance(text, str) and text else None


def _session_dict(item: SessionItem) -> dict:
    return {"app_name": item.app_name, "user_id": item.user_id, "id": item.session_id, "state": _decode_state(item.resolve("state")),
            "create_time": item.create_time, "update_time": item.update_time, "marker": item.update_marker}


def _event_dict(item: EventItem) -> dict:
    data = json.loads(item.event_json) if item.event_json is not None else json.loads(ddb.resolve_ref(item.ref("event_json").model_dump()))
    if isinstance(data, str):         # an offloaded string attribute is stored in S3 as a JSON string literal
        data = json.loads(data)
    return {**data, "id": item.event_id, "invocation_id": item.invocation_id, "timestamp": data.get("timestamp", item.timestamp)}


class DynamoDBAgentSessionsStore:
    backend = "dynamodb"

    # ------------------------------------------------------------------ state items

    def _state_op(self, model: type, pk: str, sk: str, existing: Any, delta: dict[str, Any], now: float, fields: dict) -> list[ddb.TxOp]:
        """Merge ``delta`` into an app/user state item: create it when absent, ``SET state.<k>`` per key when present."""
        race = _StateRace("state item changed")
        if existing is None:
            item = model(PK=pk, SK=sk, state=_state_map(delta), update_time=now, version=1, **fields)
            return [typed.tx_put(item, ddb.NOT_EXISTS, race, "state")]
        if not delta:
            return []
        names, values, sets = {"#st": "state", "#ut": "update_time", "#ver": "version"}, {":ut": now, ":zero": 0, ":one": 1}, []
        if existing.ref("state") is not None:                       # offloaded map: rewrite it whole
            merged = {**(existing.resolve("state") or {}), **_state_map(delta)}
            names["#sr"] = "state_ref"
            values[":whole"] = merged
            sets.append("#st = :whole")
            suffix = " REMOVE #sr"
        else:
            suffix = ""
            for i, (k, v) in enumerate(_state_map(delta).items()):
                names[f"#k{i}"], values[f":v{i}"] = k, v
                sets.append(f"#st.#k{i} = :v{i}")
        sets += ["#ut = :ut", "#ver = if_not_exists(#ver, :zero) + :one"]
        return [ddb.Update(CTX, pk, sk, "SET " + ", ".join(sets) + suffix, names=names, values=values, cond=ddb.EXISTS, conflict=race,
                           label="state")]

    def _read_states(self, app: str, user: str) -> tuple[AppStateItem | None, UserStateItem | None]:
        return (typed.get(AppStateItem, f"APP#{app}", "APP_STATE"), typed.get(UserStateItem, _session_pk(app, user), "USER_STATE"))

    # ------------------------------------------------------------------ ADK operations

    def create_session(self, app_name: str, user_id: str, session_id: str, *, state: dict[str, Any], app_delta: dict[str, Any],
                       user_delta: dict[str, Any], now: float) -> dict:
        _check_ids(app_name, user_id, session_id)
        pk, sk = _session_pk(app_name, user_id), f"SESSION#{session_id}"
        item = SessionItem(
            PK=pk, SK=sk, GSI1PK=f"APP#{app_name}", GSI1SK=f"UPD#{_iso(now)}#{user_id}#{session_id}", GSI2PK=f"SID#{app_name}#{session_id}",
            GSI2SK=f"USER#{user_id}", app_name=app_name, user_id=user_id, session_id=session_id, state=_state_map(state), create_time=now,
            update_time=now, update_marker="v1", version=1, event_count=0)
        for attempt in range(3):
            app_item, user_item = self._read_states(app_name, user_id)
            ops = [typed.tx_put(item, ddb.NOT_EXISTS, SessionAlreadyExists(f"Session with id {session_id} already exists."), "session"),
                   *self._state_op(AppStateItem, f"APP#{app_name}", "APP_STATE", app_item, app_delta, now, {"app_name": app_name}),
                   *self._state_op(UserStateItem, _session_pk(app_name, user_id), "USER_STATE", user_item, user_delta, now,
                                   {"app_name": app_name, "user_id": user_id})]
            try:
                ddb.transact(ops)
                break
            except _StateRace:
                if attempt == 2:
                    raise
        return {**_session_dict(item), "state": dict(state),
                "app_state": {**_decode_state(app_item.resolve("state") if app_item else None), **app_delta},
                "user_state": {**_decode_state(user_item.resolve("state") if user_item else None), **user_delta}}

    def get_session(self, app_name: str, user_id: str, session_id: str, *, num_recent_events: int | None = None,
                    after_timestamp: float | None = None) -> dict | None:
        item = typed.get(SessionItem, _session_pk(app_name, user_id), f"SESSION#{session_id}")
        if item is None:
            return None
        events = [] if num_recent_events == 0 else self._recent_events(app_name, user_id, session_id, num_recent_events, after_timestamp)
        app_item, user_item = self._read_states(app_name, user_id)
        return {**_session_dict(item), "events": events,
                "app_state": _decode_state(app_item.resolve("state") if app_item else None),
                "user_state": _decode_state(user_item.resolve("state") if user_item else None)}

    def _recent_events(self, app: str, user: str, sid: str, limit: int | None, after: float | None) -> list[dict]:
        """Newest ``limit`` events (all when None) at or after ``after``, returned oldest first."""
        pk, out, token = _events_pk(app, user, sid), [], None
        between = (f"EVT#{_micros(after):017d}" if after else "EVT#", "EVT#99999999999999999~")
        while limit is None or len(out) < limit:
            page = typed.query(EventItem, pk, sk_between=between, forward=False, limit=200 if limit is None else min(200, limit - len(out)),
                               next_token=token)
            out += page.items
            token = page.next_token
            if not token:
                break
        return [_event_dict(i) for i in reversed(out)]

    def list_sessions(self, app_name: str, user_id: str | None = None) -> dict:
        """Sessions oldest-activity first (ADK order: update time, user, id) with their state maps, no events."""
        if user_id is not None:
            items = self._pages(SessionItem, _session_pk(app_name, user_id), sk_begins="SESSION#")
        else:
            keys = self._pages(SessionIndexRow, f"APP#{app_name}", index="GSI1")
            items = typed.batch_get(SessionItem, [(r.PK, r.SK) for r in keys])
        items.sort(key=lambda i: (i.update_time, i.user_id, i.session_id))
        app_item = typed.get(AppStateItem, f"APP#{app_name}", "APP_STATE")
        users = {user_id} if user_id is not None else {i.user_id for i in items}
        user_states = {u.user_id: _decode_state(u.resolve("state")) for u in typed.batch_get(
            UserStateItem, [(_session_pk(app_name, u), "USER_STATE") for u in sorted(users)])}
        return {"sessions": [_session_dict(i) for i in items], "app_state": _decode_state(app_item.resolve("state") if app_item else None),
                "user_states": user_states}

    def get_user_state(self, app_name: str, user_id: str) -> dict[str, Any]:
        item = typed.get(UserStateItem, _session_pk(app_name, user_id), "USER_STATE")
        return _decode_state(item.resolve("state")) if item else {}

    def append_event(self, app_name: str, user_id: str, session_id: str, *, event: dict, expected_marker: str | None,
                     last_update_time: float, last_event_id: str | None, session_delta: dict[str, Any], app_delta: dict[str, Any],
                     user_delta: dict[str, Any]) -> dict:
        """One transaction: the SESSION counters/state under the marker condition, the EVENT item, and the app/user state."""
        pk, sk = _session_pk(app_name, user_id), f"SESSION#{session_id}"
        event_id, ts = str(event["id"]), float(event["timestamp"])
        for attempt in range(3):
            item = typed.get(SessionItem, pk, sk)
            if item is None:
                raise SessionNotFound(f"Session {session_id} not found.")
            if expected_marker is not None:
                if expected_marker != item.update_marker:
                    raise StaleSession("The session has been modified by another writer.")
            elif item.update_time > last_update_time and not self._latest_is(app_name, user_id, session_id, last_event_id):
                raise StaleSession("The session has been modified by another writer.")
            version = (item.version or 0) + 1
            marker = f"v{version}"
            names = {"#ut": "update_time", "#g1": "GSI1SK", "#um": "update_marker", "#ver": "version", "#ec": "event_count"}
            values = {":ut": ts, ":g1": f"UPD#{_iso(ts)}#{user_id}#{session_id}", ":nm": marker, ":nv": version, ":zero": 0,
                      ":one": 1, ":stored": item.update_marker}
            sets = ["#ut = :ut", "#g1 = :g1", "#um = :nm", "#ver = :nv", "#ec = if_not_exists(#ec, :zero) + :one"]
            if item.first_user_text is None and (text := _first_text(event)):
                names["#ft"], values[":ft"] = "first_user_text", text
                sets.append("#ft = if_not_exists(#ft, :ft)")
            suffix = ""
            if item.ref("state") is not None and session_delta:
                names["#st"], names["#sr"] = "state", "state_ref"
                values[":whole"] = {**(item.resolve("state") or {}), **_state_map(session_delta)}
                sets.append("#st = :whole")
                suffix = " REMOVE #sr"
            elif session_delta:
                names["#st"] = "state"
                for i, (k, v) in enumerate(_state_map(session_delta).items()):
                    names[f"#k{i}"], values[f":v{i}"] = k, v
                    sets.append(f"#st.#k{i} = :v{i}")
            advance = ddb.Update(CTX, pk, sk, "SET " + ", ".join(sets) + suffix, names=names, values=values,
                                 cond=ddb.Cond("attribute_exists(PK) AND #um = :stored"),
                                 conflict=StaleSession("The session has been modified by another writer."), label="session")
            record = EventItem(PK=_events_pk(app_name, user_id, session_id), SK=_event_sk(ts, event_id), app_name=app_name, user_id=user_id,
                               session_id=session_id, event_id=event_id, invocation_id=str(event.get("invocation_id", "")), timestamp=ts,
                               author=str(event.get("author", "")), partial=bool(event.get("partial") or False), event_json=_jdump(event))
            app_item, user_item = self._read_states(app_name, user_id)
            ops = [advance, typed.tx_put(record, ddb.NOT_EXISTS, StaleSession(f"Event {event_id} was already appended."), "event")]
            if app_delta:
                ops += self._state_op(AppStateItem, f"APP#{app_name}", "APP_STATE", app_item, app_delta, ts, {"app_name": app_name})
            if user_delta:
                ops += self._state_op(UserStateItem, pk, "USER_STATE", user_item, user_delta, ts,
                                      {"app_name": app_name, "user_id": user_id})
            try:
                ddb.transact(ops)
                return {"update_time": ts, "marker": marker}
            except _StateRace:
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def _latest_is(self, app: str, user: str, sid: str, event_id: str | None) -> bool:
        latest = typed.query(EventItem, _events_pk(app, user, sid), forward=False, limit=1).items
        return (latest[0].event_id if latest else None) == event_id

    def delete_session(self, app_name: str, user_id: str, session_id: str) -> None:
        """Remove the SESSION item (a missing one is a no-op), then its events and their S3 objects in bounded pages."""
        _check_ids(app_name, user_id, session_id)
        ddb.transact([ddb.Delete(CTX, _session_pk(app_name, user_id), f"SESSION#{session_id}")])
        self.purge_events(app_name, user_id, session_id, max_pages=PURGE_PAGES)

    def purge_events(self, app_name: str, user_id: str, session_id: str, *, max_pages: int | None = None) -> int:
        """Delete the events of a session (and their offloaded objects); the purge consumer calls it for every removed SESSION."""
        pk, deleted, pages = _events_pk(app_name, user_id, session_id), 0, 0
        while max_pages is None or pages < max_pages:
            page = typed.query(EventItem, pk, limit=100).items
            if not page:
                break
            for event in page:
                if (ref := event.ref("event_json")) is not None:
                    ddb.client("s3").delete_object(Bucket=ref.bucket, Key=ref.key)
            ddb.transact([ddb.Delete(CTX, event.PK, event.SK) for event in page])
            deleted += len(page)
            pages += 1
        return deleted

    # ------------------------------------------------------------------ links (requirement 70 W-AS5)

    def link_session_op(self, app_name: str, user_id: str, session_id: str, student_id: str) -> ddb.TxOp:
        """The SESSION update a learner link adds to its own transaction: only ``linked_student_id`` / ``linked_at`` change, and the
        marker is untouched so ADK stale-session detection is unaffected. Fails when the session is gone or linked to someone else."""
        return ddb.Update(
            CTX, _session_pk(app_name, user_id), f"SESSION#{session_id}",
            "SET #ls = :sid, #la = if_not_exists(#la, :now)", names={"#ls": "linked_student_id", "#la": "linked_at"},
            values={":sid": str(student_id), ":now": ddb.now_iso()},
            cond=ddb.Cond("attribute_exists(PK) AND (attribute_not_exists(#ls) OR #ls = :sid)"),
            conflict=SessionLinkedElsewhere("agent session is linked to another student or does not exist"), label="agent_session_link")

    # ------------------------------------------------------------------ link seam read by mathbank-rest

    def get_availability(self) -> bool:
        return typed.get(AgentSessionsMeta, "META#SCHEMA", "META") is not None

    def exists_session(self, app_name: str, user_id: str, session_id: str) -> bool:
        return typed.get(SessionItem, _session_pk(app_name, user_id), f"SESSION#{session_id}", consistent=False) is not None

    def get_session_facts(self, keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], dict]:
        found = {(i.app_name, i.user_id, i.session_id): i for i in typed.batch_get(
            SessionItem, [(_session_pk(a, u), f"SESSION#{s}") for a, u, s in keys], consistent=False)}
        return {k: {"session_updated_at": _dt(i.update_time), "event_count": i.event_count or 0, "first_message": i.first_user_text}
                for k, i in found.items()}

    def count_unlinked(self, linked: set[tuple[str, str, str]]) -> int:
        apps = {DEFAULT_APP_NAME} | {k[0] for k in linked}
        existing_linked = len(self.get_session_facts(sorted(linked)))
        total = sum(self._count_app(app) for app in apps)
        return max(total - existing_linked, 0)

    def _count_app(self, app: str) -> int:
        total, start = 0, None
        while True:
            kw: dict[str, Any] = {"TableName": ddb.table_name(CTX), "IndexName": "GSI1", "Select": "COUNT",
                                  "KeyConditionExpression": "#p = :a", "ExpressionAttributeNames": {"#p": "GSI1PK"},
                                  "ExpressionAttributeValues": {":a": {"S": f"APP#{app}"}}}
            if start:
                kw["ExclusiveStartKey"] = start
            r = ddb.client().query(**kw)
            total += r["Count"]
            start = r.get("LastEvaluatedKey")
            if not start:
                return total

    def list_session_owners(self, app_name: str, session_id: str) -> list[str]:
        return [r.GSI2SK.removeprefix("USER#") for r in self._pages(SessionIndexRow, f"SID#{app_name}#{session_id}", index="GSI2")]

    def read_session_body(self, app_name: str, user_id: str, session_id: str) -> tuple[dict | None, list[dict]]:
        item = typed.get(SessionItem, _session_pk(app_name, user_id), f"SESSION#{session_id}")
        if item is None:
            return None, []
        events = self._recent_events(app_name, user_id, session_id, MAX_BODY_EVENTS, None)
        return ({"create_time": _dt(item.create_time), "update_time": _dt(item.update_time)},
                [{"timestamp": _dt(e["timestamp"]).isoformat(), "event_data": e} for e in events])

    # ------------------------------------------------------------------ paging helpers

    @staticmethod
    def _pages(model: type, pk: str, **kw: Any) -> list:
        out, token = [], None
        while True:
            page = typed.query(model, pk, limit=200, next_token=token, **kw)
            out += page.items
            token = page.next_token
            if not token:
                return out
