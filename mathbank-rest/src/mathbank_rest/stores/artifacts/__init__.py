"""Artifacts store (requirement 71 WP8), one flag ``ARTIFACTS_STORE=postgres|dynamodb|frozen[:backend]``.

``PostgresArtifactsStore`` is today's SQL (``artifact_runtime`` schema, driven by ``mathbank_rest.artifact_runtime``);
``DynamoDBArtifactsStore`` is the ``mb-artifacts`` implementation (requirement 70 C4: ARTREQ, BUNDLE with embedded assets and
lineage, BUNDLETAG, UNIQUE sentinels, VALIDATION, AUDIT; embeddings only in S3 Vectors). Both raise
``artifact_runtime.ArtifactError``. Loaded lazily so the DynamoDB store never imports the Postgres one.
"""
from __future__ import annotations

from typing import Any

__all__ = ["ArtifactsStore", "DynamoDBArtifactsStore", "PostgresArtifactsStore"]


def __getattr__(name: str) -> Any:
    if name == "PostgresArtifactsStore":
        from mathbank_rest.stores.artifacts.postgres import PostgresArtifactsStore

        return PostgresArtifactsStore
    if name == "DynamoDBArtifactsStore":
        from mathbank_rest.stores.artifacts.dynamodb import DynamoDBArtifactsStore

        return DynamoDBArtifactsStore
    if name == "ArtifactsStore":
        from mathbank_rest.stores.artifacts.protocol import ArtifactsStore

        return ArtifactsStore
    raise AttributeError(name)
