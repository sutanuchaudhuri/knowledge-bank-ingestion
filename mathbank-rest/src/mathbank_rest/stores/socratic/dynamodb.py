"""``socratic`` store on DynamoDB (``mb-socratic``), requirement 70 C5 and requirement 71 WP9.

Composed from ``drafts`` (strategies, drafts, revisions, reviews) and ``previews`` (synthetic previews); canonical sources come from
``mb-content`` (``sources``). Nothing here scans or touches PostgreSQL. Staff authentication (cookie, CSRF, capability) is unchanged
and stays in ``socratic_auth``: the store receives the resolved ``StaffActor``.
"""
from __future__ import annotations

from mathbank_rest.stores.socratic.drafts import DraftsDynamoDB
from mathbank_rest.stores.socratic.previews import PreviewsDynamoDB


class DynamoDBSocraticStore(DraftsDynamoDB, PreviewsDynamoDB):
    backend = "dynamodb"
