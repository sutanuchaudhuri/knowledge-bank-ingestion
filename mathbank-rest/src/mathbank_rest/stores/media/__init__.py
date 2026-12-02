"""Attempt-media store (requirement 71 WP8), one flag ``MEDIA_STORE=postgres|dynamodb|frozen[:backend]``.

``PostgresMediaStore`` is today's SQL (``attempt_media`` schema, driven by ``mathbank_rest.attempt_media``);
``DynamoDBMediaStore`` is the ``mb-media`` implementation (requirement 70 C4: SUBMISSION head as the CAS root, SUBREF,
ASSET, immutable TRANSCRIPT / APPROVAL / ASMTRUN / EVTBLOCK versions, LATTEMPTREF). Both raise
``stores.media.errors.MediaError``. Loaded lazily so the DynamoDB store never imports the Postgres one.
"""
from __future__ import annotations

from typing import Any

__all__ = ["DynamoDBMediaStore", "MediaError", "MediaStore", "PostgresMediaStore"]


def __getattr__(name: str) -> Any:
    if name == "PostgresMediaStore":
        from mathbank_rest.stores.media.postgres import PostgresMediaStore

        return PostgresMediaStore
    if name == "DynamoDBMediaStore":
        from mathbank_rest.stores.media.dynamodb import DynamoDBMediaStore

        return DynamoDBMediaStore
    if name == "MediaStore":
        from mathbank_rest.stores.media.protocol import MediaStore

        return MediaStore
    if name == "MediaError":
        from mathbank_rest.stores.media.errors import MediaError

        return MediaError
    raise AttributeError(name)
