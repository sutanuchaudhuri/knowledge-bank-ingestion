"""The composed live store (requirement 71 WP7): area mixins must not shadow each other, both backends implement the Protocol, and the
read/write split the cutover ``frozen`` mode relies on is right.

Same rule as ``test_wp5_composition`` / ``test_wp6_composition``: a method name (private helpers included) that two areas define silently
resolves to the first mixin of the MRO.
"""
from __future__ import annotations

import collections
import inspect

import pytest

from mathbank_rest import stores
from mathbank_rest.stores.live import DynamoDBLiveStore, PostgresLiveStore
from mathbank_rest.stores.live import activities, commands, plans, recommendations, sessions, widgets
from mathbank_rest.stores.live.protocol import LiveStore

MIXINS = (sessions.SessionsMixin, commands.CommandsMixin, activities.ActivitiesMixin, widgets.WidgetsMixin,
          recommendations.RecommendationsMixin, plans.PlansMixin)
PROTOCOL = {n for n, _ in inspect.getmembers(LiveStore, inspect.isfunction) if not n.startswith('_')}
# Operations that only read: exactly the Protocol methods the frozen proxy lets through.
READS = {"get_participant", "get_staff_access", "get_snapshot", "get_time_state", "get_realtime_head", "get_activity_aggregate",
         "get_handoff_packet", "get_tutor_context", "get_widget_validation", "get_widget_spec", "get_plan", "get_chat",
         "list_sessions", "list_admin_sessions", "list_events", "list_session_activities", "list_activity_responses",
         "list_recommendations", "list_takeovers", "list_commands", "list_learner_live_sessions", "list_learner_live_activities",
         "list_widget_specs", "list_plans", "list_plan_chats", "list_plan_sessions", "list_chat_messages", "list_patches"}


def test_no_two_areas_define_the_same_method():
    owners = collections.defaultdict(list)
    for mixin in MIXINS:
        for name, value in vars(mixin).items():
            if not name.startswith("__") and (inspect.isfunction(value) or isinstance(value, staticmethod)):
                owners[name].append(mixin.__name__)
    assert {n: o for n, o in owners.items() if len(o) > 1} == {}


@pytest.mark.parametrize("store", [PostgresLiveStore, DynamoDBLiveStore])
def test_both_backends_implement_the_protocol_with_the_same_signatures(store):
    for name in PROTOCOL:
        assert hasattr(store, name), name
        declared = inspect.signature(getattr(LiveStore, name))
        actual = inspect.signature(getattr(store, name))
        assert list(declared.parameters) == list(actual.parameters), (name, declared, actual)


def test_both_backends_expose_the_same_public_interface():
    pg = {m for m in dir(PostgresLiveStore) if not m.startswith("_")}
    dd = {m for m in dir(DynamoDBLiveStore) if not m.startswith("_")}
    assert pg - dd == set() and dd - pg == set(), (pg - dd, dd - pg)
    assert pg - {"backend"} == PROTOCOL


def test_the_frozen_proxy_classifies_every_operation_correctly():
    for name in PROTOCOL:
        assert name.startswith(stores.READ_PREFIXES) == (name in READS), name


def test_the_flag_selects_each_backend_lazily():
    assert stores.IMPLEMENTATIONS["live"]["postgres"].endswith("PostgresLiveStore")
    assert stores.IMPLEMENTATIONS["live"]["dynamodb"].endswith("DynamoDBLiveStore")
    assert stores.settings.live_store == "postgres"                               # the default is unchanged
