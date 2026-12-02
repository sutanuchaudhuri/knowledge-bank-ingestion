"""Shared moto setup for the WP9 tests: ``mb-socratic``, ``mb-agent-sessions`` and ``mb-audit`` as provisioned
(``mathbank-db/aws/dynamo/specs/staff.py``: GSI projections included, because a query that reads an unprojected attribute must
fail here exactly like it does on the real table)."""
from __future__ import annotations

import pytest

from mathbank_rest.stores import ddb as toolkit
from mathbank_rest.stores import reset_for_tests

SOCRATIC_GSI1 = ("code", "domain", "label", "status", "phases", "title", "revision", "content_hash", "updated_at", "archived_at")
SOCRATIC_GSI2 = ("workflow_revision", "status", "state_version", "created_at", "updated_at", "content_hash")
AGENT_GSI1 = ("update_time", "create_time", "event_count", "first_user_text", "linked_student_id")

TABLES = {
    "socratic": {"GSI1": ("INCLUDE", SOCRATIC_GSI1), "GSI2": ("INCLUDE", SOCRATIC_GSI2)},
    "agent-sessions": {"GSI1": ("INCLUDE", AGENT_GSI1), "GSI2": ("KEYS_ONLY", ())},
    "audit": {"GSI1": ("ALL", ()), "GSI2": ("KEYS_ONLY", ()), "GSI3": ("KEYS_ONLY", ())},
}


def create_table(client, ctx: str, env: str = "ut") -> None:
    gsis, attrs = [], ["PK", "SK"]
    for name, (projection, include) in TABLES[ctx].items():
        attrs += [f"{name}PK", f"{name}SK"]
        spec = {"ProjectionType": projection}
        if projection == "INCLUDE":
            spec["NonKeyAttributes"] = list(include)
        gsis.append({"IndexName": name, "KeySchema": [{"AttributeName": f"{name}PK", "KeyType": "HASH"},
                                                      {"AttributeName": f"{name}SK", "KeyType": "RANGE"}], "Projection": spec})
    client.create_table(
        TableName=f"mb-{ctx}-{env}", AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in attrs],
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=gsis, BillingMode="PAY_PER_REQUEST")


@pytest.fixture(name="wp9")
def wp9_fixture(ddb):
    """``ddb`` (moto DynamoDB + S3) plus the three WP9 tables."""
    for ctx in TABLES:
        create_table(ddb, ctx)
    reset_for_tests()
    yield ddb


def all_items(ctx: str) -> list[dict]:
    """Every item of a table (test inspection only; the stores never scan)."""
    out, kw = [], {}
    while True:
        r = toolkit.client().scan(TableName=toolkit.table_name(ctx), **kw)
        out += [toolkit._des_item(i) for i in r["Items"]]
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
