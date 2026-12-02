"""Socratic Studio store (requirement 71 WP9): ``SOCRATIC_STORE=postgres|dynamodb|frozen[:backend]``.

``PostgresSocraticStore`` delegates to ``socratic_service`` / ``socratic_preview``; ``DynamoDBSocraticStore`` is the ``mb-socratic``
implementation. Loaded lazily so the DynamoDB store never imports the Postgres one.
"""
from __future__ import annotations

from typing import Any

__all__ = ["DynamoDBSocraticStore", "PostgresSocraticStore"]


def __getattr__(name: str) -> Any:
    if name == "PostgresSocraticStore":
        from mathbank_rest.stores.socratic.postgres import PostgresSocraticStore

        return PostgresSocraticStore
    if name == "DynamoDBSocraticStore":
        from mathbank_rest.stores.socratic.dynamodb import DynamoDBSocraticStore

        return DynamoDBSocraticStore
    raise AttributeError(name)
