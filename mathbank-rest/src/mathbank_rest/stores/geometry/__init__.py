"""Geometry store (requirement 71 WP8), one flag ``GEOMETRY_STORE=postgres|dynamodb|frozen[:backend]``.

A geometry store *is* the scene repository the ``geometry_scene`` router expects (create, apply, commit_candidate,
lookup_receipt, read, current, frames, save_run, read_run, list_runs, review_run) plus ``list_scenes`` and
``list_runs_by_review``. ``PostgresGeometryStore`` is ``geometry_storage.PostgresGeometryRepository`` (today's SQL);
``DynamoDBGeometryStore`` is the ``mb-geometry`` implementation (requirement 70 C4). Loaded lazily.
"""
from __future__ import annotations

from typing import Any

__all__ = ["DynamoDBGeometryStore", "GeometryStore", "PostgresGeometryStore"]


def __getattr__(name: str) -> Any:
    if name == "PostgresGeometryStore":
        from mathbank_rest.geometry_storage import PostgresGeometryRepository

        return PostgresGeometryRepository
    if name == "DynamoDBGeometryStore":
        from mathbank_rest.stores.geometry.dynamodb import DynamoDBGeometryStore

        return DynamoDBGeometryStore
    if name == "GeometryStore":
        from mathbank_rest.stores.geometry.protocol import GeometryStore

        return GeometryStore
    raise AttributeError(name)
