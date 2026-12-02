"""``live`` store on DynamoDB (``mb-live``): requirement 70 C3, requirement 71 WP7.

Composed from area mixins on one commit path (``core.commit``: SEQ compare-and-set + events + receipt in a single
``TransactWriteItems``): sessions and the event cursor, the command pipeline, activities, widgets, recommendations and
presentation plans. Typed models only (``models/manual/live_runtime.py``), no scans, no PostgreSQL.
"""
from __future__ import annotations

from mathbank_rest.stores.live.activities import ActivitiesMixin
from mathbank_rest.stores.live.commands import CommandsMixin
from mathbank_rest.stores.live.plans import PlansMixin
from mathbank_rest.stores.live.recommendations import RecommendationsMixin
from mathbank_rest.stores.live.sessions import SessionsMixin
from mathbank_rest.stores.live.widgets import WidgetsMixin


class DynamoDBLiveStore(SessionsMixin, CommandsMixin, ActivitiesMixin, WidgetsMixin, RecommendationsMixin, PlansMixin):
    backend = "dynamodb"
