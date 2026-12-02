"""WP8 composition: both backends of each context expose the whole Protocol, the flags select them, and a ``frozen`` context keeps
reading while every write is refused (a method is a read exactly when its name starts with a ``READ_PREFIXES`` entry)."""
from __future__ import annotations

import inspect

import pytest

from mathbank_rest import stores
from mathbank_rest.config import settings
from mathbank_rest.stores.artifacts import DynamoDBArtifactsStore, PostgresArtifactsStore
from mathbank_rest.stores.artifacts.protocol import ArtifactsStore
from mathbank_rest.stores.errors import StoreFrozen
from mathbank_rest.stores.geometry import DynamoDBGeometryStore, PostgresGeometryStore
from mathbank_rest.stores.geometry.protocol import GeometryStore
from mathbank_rest.stores.media import DynamoDBMediaStore, PostgresMediaStore
from mathbank_rest.stores.media.protocol import MediaStore

READS = {
    "media": {"list_submissions", "get_submission", "get_submission_head", "list_events", "get_asset", "get_approved_steps",
              "get_approved_assessment", "get_canonical_context"},
    "artifacts": {"get_request", "list_requests", "list_admin_requests", "get_bundle", "get_bundle_detail", "list_bundles", "list_assets",
                  "get_asset_bytes", "get_frames", "get_frame_svg", "search_bundles", "find_similar"},
    "geometry": {"lookup_receipt", "read", "current", "frames", "list_scenes", "read_run", "list_runs"},
}
CASES = [
    ("media", MediaStore, PostgresMediaStore, DynamoDBMediaStore),
    ("artifacts", ArtifactsStore, PostgresArtifactsStore, DynamoDBArtifactsStore),
    ("geometry", GeometryStore, PostgresGeometryStore, DynamoDBGeometryStore),
]


def protocol_methods(protocol) -> set[str]:
    return {n for n, v in vars(protocol).items() if not n.startswith("_") and inspect.isfunction(v)}


@pytest.mark.parametrize(("ctx", "protocol", "postgres", "dynamodb"), CASES)
def test_both_backends_implement_the_protocol(ctx, protocol, postgres, dynamodb):
    wanted = protocol_methods(protocol)
    for impl in (postgres, dynamodb):
        missing = {m for m in wanted if not callable(getattr(impl, m, None))}
        assert not missing, f"{impl.__name__} lacks {sorted(missing)}"
    for name in wanted:
        a, b = (inspect.signature(getattr(i, name)).parameters for i in (postgres, dynamodb))
        assert list(a) == list(b), f"{ctx}.{name}: {list(a)} != {list(b)}"


@pytest.mark.parametrize(("ctx", "protocol", "postgres", "dynamodb"), CASES)
def test_reads_are_exactly_the_methods_the_frozen_proxy_serves(ctx, protocol, postgres, dynamodb):
    names = protocol_methods(protocol)
    assert {n for n in names if n.startswith(stores.READ_PREFIXES)} == READS[ctx]


def test_the_flags_pick_the_implementation(monkeypatch):
    for ctx, flag in (("media", "media_store"), ("artifacts", "artifacts_store"), ("geometry", "geometry_store")):
        assert stores.parse_mode(getattr(settings, flag)) == ("postgres", "postgres")            # default behaviour unchanged
        assert {b: t.rpartition(":")[2] for b, t in stores.IMPLEMENTATIONS[ctx].items()} == {
            "postgres": f"Postgres{ctx.capitalize()}Store", "dynamodb": f"DynamoDB{ctx.capitalize()}Store"}
    from mathbank_rest.geometry_storage import PostgresGeometryRepository

    assert PostgresGeometryStore is PostgresGeometryRepository                                   # the Postgres repository is the store
    for flag, cls in (("media_store", DynamoDBMediaStore), ("artifacts_store", DynamoDBArtifactsStore),
                      ("geometry_store", DynamoDBGeometryStore)):
        monkeypatch.setattr(settings, flag, "dynamodb")
        ctx = flag.removesuffix("_store")
        assert isinstance(stores.get_store(ctx), cls)


def test_a_frozen_context_reads_but_refuses_writes(monkeypatch):
    for flag in ("media_store", "artifacts_store", "geometry_store"):
        monkeypatch.setattr(settings, flag, "frozen:dynamodb")
    media = stores.get_store("media")
    assert isinstance(media, stores.FrozenProxy)
    for write in (lambda: media.create_submission({}, "x"), lambda: media.approve("s", {}, 1), lambda: media.withdraw_submission("s", {})):
        with pytest.raises(StoreFrozen):
            write()
    artifacts = stores.get_store("artifacts")
    for write in (lambda: artifacts.create_request(None, {}), lambda: artifacts.publish_bundle("b", {}), lambda: artifacts.retire_bundle("b", "r", {})):
        with pytest.raises(StoreFrozen):
            write()
    geometry = stores.get_store("geometry")
    for write in (lambda: geometry.create(None, "o"), lambda: geometry.save_run("o", "r", {}), lambda: geometry.review_run("o", "r", {})):
        with pytest.raises(StoreFrozen):
            write()
    assert callable(geometry.current) and callable(geometry.read) and callable(media.get_submission)    # reads pass through the proxy
