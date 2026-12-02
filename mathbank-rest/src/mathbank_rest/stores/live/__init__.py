"""Live store (requirement 71 WP7), one flag ``LIVE_STORE=postgres|dynamodb|frozen[:backend]``.

``PostgresLiveStore`` calls today's SQL (``live_runtime``, ``authoring``) at call time; ``DynamoDBLiveStore`` is the
``mb-live`` implementation (design C3). Loaded lazily so the DynamoDB store never imports the PostgreSQL one.
"""
from __future__ import annotations

from typing import Any

__all__ = ["DynamoDBLiveStore", "PostgresLiveStore"]


def __getattr__(name: str) -> Any:
    if name == "PostgresLiveStore":
        from mathbank_rest.stores.live.postgres import PostgresLiveStore

        return PostgresLiveStore
    if name == "DynamoDBLiveStore":
        from mathbank_rest.stores.live.dynamodb import DynamoDBLiveStore

        return DynamoDBLiveStore
    raise AttributeError(name)
