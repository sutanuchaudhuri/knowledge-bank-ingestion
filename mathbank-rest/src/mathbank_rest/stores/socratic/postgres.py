"""``socratic`` store, PostgreSQL backend: delegates, at call time, to the SQL in ``socratic_service`` and ``socratic_preview``
(``orchestration.socratic_*``), so behaviour is unchanged and tests that monkeypatch those modules keep working. What only the
DynamoDB design has answers ``StoreNotImplemented`` (HTTP 501)."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from mathbank_rest.stores.errors import StoreNotImplemented


def _only_dynamodb(what: str) -> StoreNotImplemented:
    return StoreNotImplemented(f"{what} needs SOCRATIC_STORE=dynamodb", context="socratic", backend="postgres")


class PostgresSocraticStore:
    backend = "postgres"

    @staticmethod
    def _service():
        from mathbank_rest import socratic_service

        return socratic_service

    @staticmethod
    def _preview():
        from mathbank_rest import socratic_preview

        return socratic_preview

    def read_ready(self) -> None:
        raise _only_dynamodb("read_ready")      # the Postgres readiness probe stays in socratic_app.health

    def list_strategies(self):
        return self._service().strategies()

    def list_resources(self, q: str, limit: int, offset: int) -> dict:
        return self._service().resources(q, limit, offset)

    def list_workflows(self, actor, limit: int, offset: int = 0, *, archived: bool = False, next_token: str | None = None) -> dict:
        if archived or next_token:
            raise _only_dynamodb("archived drafts and next_token paging")
        return self._service().list_workflows(actor, limit, offset)

    def get_workflow(self, workflow_id: UUID, actor, revision: int | None = None):
        return self._service().get_workflow(workflow_id, actor, revision)

    def create_workflow(self, body, actor, key: str):
        return self._service().create_workflow(body, actor, key)

    def update_workflow(self, workflow_id: UUID, body, actor, key: str):
        return self._service().update_workflow(workflow_id, body, actor, key)

    def validate_workflow(self, workflow_id: UUID, expected_hash: str, actor):
        return self._service().validate_workflow(workflow_id, expected_hash, actor)

    def start_preview(self, workflow_id: UUID, body, actor) -> dict:
        return self._preview().start_preview(workflow_id, body, actor)

    def get_preview(self, preview_id: UUID, actor) -> dict:
        return self._preview().get_preview(preview_id, actor)

    def respond_preview(self, preview_id: UUID, body, actor) -> dict:
        return self._preview().respond(preview_id, body, actor)

    def assist_preview(self, preview_id: UUID, body, actor) -> dict:
        return self._preview().assist(preview_id, body, actor)

    def reveal_preview(self, preview_id: UUID, body, actor) -> dict:
        return self._preview().reveal(preview_id, body, actor)

    def transition_preview(self, preview_id: UUID, body, actor) -> dict:
        return self._preview().transition(preview_id, body, actor)

    def list_workflow_revisions(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("the revision list (ORC-E01)")

    def list_workflow_previews(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("the preview list (ORC-E02)")

    def rename_workflow(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("rename (ORC-E06)")

    def archive_workflow(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("archive (ORC-E03)")

    def reactivate_workflow(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("reactivate (ORC-E03)")

    def close_preview(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("closing a preview (ORC-E05)")

    def list_strategy_reviews(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("strategy reviews (ORC-E04)")

    def record_strategy_review(self, *_a: Any, **_k: Any):
        raise _only_dynamodb("strategy reviews (ORC-E04)")
