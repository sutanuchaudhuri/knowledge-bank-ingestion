"""WP9 audit store on moto: the same-transaction rule (a mutation and its audit row commit or fail together), key layout and
indexes, normalisation, immutability of the item model, reads by entity / actor / request id / audit id, pagination, and the
Postgres-only/Dynamo-only seams."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from wp9_support import all_items, wp9_fixture  # noqa: F401  (fixture 'wp9')

from mathbank_rest import stores
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.audit import AuditEntry, DynamoDBAuditStore, PostgresAuditStore, audit_op
from mathbank_rest.stores.errors import (
    ConditionFailed,
    StoreFrozen,
    StoreNotImplemented,
    ValidationFailed,
)


@pytest.fixture()
def store(wp9):
    return DynamoDBAuditStore()


def entry(**kw) -> AuditEntry:
    base = {"actor_type": "ADMIN", "actor_id": "staff-1", "action": "SOCRATIC_DRAFT_SAVED", "entity_type": "SOCRATIC_WORKFLOW",
            "entity_id": str(uuid.uuid4()), "after_state": {"revision": 1}}
    return AuditEntry(**{**base, **kw})


def test_record_writes_the_design_keys_and_indexes(store):
    e = entry(request_id="req-1", before_state={"revision": 0})
    audit_id = store.record_audit(e)
    (item,) = all_items("audit")
    assert item["PK"] == f"ENTITY#SOCRATIC_WORKFLOW#{e.entity_id}" and item["SK"].startswith("AT#") and item["SK"].endswith(audit_id)
    assert item["GSI1PK"] == "ACTOR#ADMIN#staff-1" and item["GSI1SK"] == item["SK"]
    assert item["GSI2PK"] == "REQ#req-1" and item["GSI3PK"] == f"AUDIT#{audit_id}" and item["GSI3SK"] == "AUDIT"
    assert item["type"] == "AUDIT" and item["source_table"] == "mb-audit" and item["ttl"] > 0
    assert item["before_state"] == {"revision": 0} and item["after_state"] == {"revision": 1}


def test_request_index_is_sparse(store):
    store.record_audit(entry())
    (item,) = all_items("audit")
    assert "GSI2PK" not in item and "GSI2SK" not in item


def test_audit_op_commits_atomically_with_the_mutation(store):
    """The unit-of-work rule: the audit Put rides the mutation's own TransactWriteItems."""
    e = entry()
    pk = "WF#" + e.entity_id
    ddb.transact([ddb.Put("socratic", {"PK": pk, "SK": "WF", "type": "WORKFLOW", "version": 1}, ddb.NOT_EXISTS), audit_op(e)])
    assert len(all_items("audit")) == 1 and ddb.get_item("socratic", pk, "WF")
    # a failing mutation condition rolls the audit row back with it
    with pytest.raises(ConditionFailed):
        ddb.transact([ddb.Put("socratic", {"PK": pk, "SK": "WF", "type": "WORKFLOW"}, ddb.NOT_EXISTS), audit_op(e)])
    assert len(all_items("audit")) == 1


def test_entity_type_is_normalised_and_validated(store):
    store.record_audit(entry(entity_type="theorem_relation"))
    assert all_items("audit")[0]["entity_type"] == "THEOREM_RELATION"
    with pytest.raises(ValidationFailed):
        store.record_audit(entry(entity_type="bad type!"))
    with pytest.raises(ValidationFailed):
        store.record_audit(entry(actor_type="ROBOT"))


def test_anonymous_actor_and_free_form_entity_id(store):
    store.record_audit(entry(actor_type="SYSTEM", actor_id=None, entity_type="STAFF_USER", entity_id="ada@example.org",
                            action="STUDIO_SIGN_IN_FAILED"))
    page = store.list_audit(entity_type="STAFF_USER", entity_id="ada@example.org")
    assert page["items"][0]["actor_id"] == "anonymous" and page["items"][0]["action"] == "STUDIO_SIGN_IN_FAILED"


def test_list_by_entity_newest_first_with_pagination_and_action_filter(store):
    entity = str(uuid.uuid4())
    ids = [store.record_audit(entry(entity_id=entity, action="A" if i % 2 else "B")) for i in range(5)]
    first = store.list_audit(entity_type="SOCRATIC_WORKFLOW", entity_id=entity, limit=2)
    assert [r["audit_id"] for r in first["items"]] == ids[::-1][:2] and first["next_token"]
    rest = store.list_audit(entity_type="SOCRATIC_WORKFLOW", entity_id=entity, limit=10, next_token=first["next_token"])
    assert [r["audit_id"] for r in rest["items"]] == ids[::-1][2:] and rest["next_token"] is None
    only_a = store.list_audit(entity_type="SOCRATIC_WORKFLOW", entity_id=entity, action="A", limit=10)
    assert [r["audit_id"] for r in only_a["items"]] == [ids[3], ids[1]]


def test_list_by_actor_request_and_time_window(store):
    one, two = str(uuid.uuid4()), str(uuid.uuid4())
    store.record_audit(entry(entity_id=one, request_id="r-1"))
    store.record_audit(entry(entity_id=two, actor_id="staff-2", request_id="r-1"))
    assert {r["entity_id"] for r in store.list_audit(actor_type="ADMIN", actor_id="staff-1")["items"]} == {one}
    assert {r["entity_id"] for r in store.list_audit(request_id="r-1")["items"]} == {one, two}
    future = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
    assert store.list_audit(entity_type="SOCRATIC_WORKFLOW", entity_id=one, since=future)["items"] == []
    past = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    assert len(store.list_audit(entity_type="SOCRATIC_WORKFLOW", entity_id=one, since=past, until=future)["items"]) == 1


def test_a_read_needs_a_partition(store):
    with pytest.raises(ValidationFailed):
        store.list_audit(action="X")


def test_get_by_audit_id(store):
    audit_id = store.record_audit(entry())
    assert store.get_audit(audit_id)["audit_id"] == audit_id
    assert store.get_audit(str(uuid.uuid4())) is None


def test_large_state_is_offloaded_and_resolves(store):
    big = {"program": "x" * 40_000}
    audit_id = store.record_audit(entry(after_state=big))
    (item,) = all_items("audit")
    assert "after_state" not in item and item["after_state_ref"]["bytes"] > 40_000
    assert store.get_audit(audit_id)["after_state"] == big


def test_migrated_socratic_rows_still_read(store):
    """An item written by the migration (``migrated_from='pg'``) parses with the runtime model."""
    entity, audit_id = str(uuid.uuid4()), str(uuid.uuid4())
    at = "AT#00001780000000000#" + audit_id
    ddb.put_item("audit", {"PK": f"ENTITY#SOCRATIC_WORKFLOW#{entity}", "SK": at, "type": "AUDIT", "GSI1PK": "ACTOR#ADMIN#staff-1", "GSI1SK": at,
                           "GSI3PK": f"AUDIT#{audit_id}", "GSI3SK": "AUDIT", "audit_id": audit_id, "actor_type": "ADMIN", "actor_id": "staff-1",
                           "action": "SOCRATIC_DRAFT_SAVED", "entity_type": "SOCRATIC_WORKFLOW", "entity_id": entity,
                           "after_state": {"revision": 1, "content_hash": "a" * 64, "prototype_only": True}, "request_id": "k1",
                           "source_table": "audit.action_log", "created_at": "2026-06-01T00:00:00.000000Z", "migrated_from": "pg"})
    (row,) = store.list_audit(entity_type="SOCRATIC_WORKFLOW", entity_id=entity)["items"]
    assert row["audit_id"] == audit_id and row["after_state"]["revision"] == 1


def test_postgres_store_has_no_unit_of_work_op_and_registry_wires_both():
    with pytest.raises(StoreNotImplemented):
        PostgresAuditStore().audit_op(entry())
    assert stores.IMPLEMENTATIONS["audit"].keys() == {"postgres", "dynamodb"}


def test_frozen_audit_rejects_writes_but_serves_reads(store):
    audit_id = store.record_audit(entry())
    frozen = stores.FrozenProxy("audit", store)
    assert frozen.get_audit(audit_id)["audit_id"] == audit_id
    with pytest.raises(StoreFrozen):
        frozen.record_audit(entry())


def test_typed_model_rejects_undeclared_attributes():
    from mathbank_rest.models.manual.audit import RuntimeAudit
    from mathbank_rest.stores.errors import ItemSchemaError

    item = RuntimeAudit(PK="ENTITY#X#1", SK="AT#00000000000000001#" + str(uuid.uuid4()), audit_id=str(uuid.uuid4()), actor_type="ADMIN",
                        actor_id="a", action="A", entity_type="X", entity_id="1", created_at=ddb.now_iso(), surprise="x")
    with pytest.raises(ItemSchemaError):
        typed.prepare(item)
