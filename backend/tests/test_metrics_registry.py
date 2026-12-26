"""The DB-derived gauge collector must not collide with any statically registered metric.

Regression (Phase 7, real container run): against a migrated database the collector emitted
`aurora_outbox_dead_lettered_events`, which a static relay Gauge also registered, so the API crashed at import with
`DuplicateTimeseries`. Unit tests missed it because at import time their database had no tables, so the collector
emitted only `aurora_db_gauges_scrape_ok`. This test drives the collector with a full snapshot instead.
"""
from prometheus_client import REGISTRY, CollectorRegistry

from app import metrics

FULL_SNAPSHOT = {"ok": 1, "unpublished": 3, "oldest_age": 12.5, "dead": 1, "kill_global": 0, "kill_tenant": 2}


class _FullCollector(metrics.DbGaugesCollector):
    def _snapshot(self) -> dict:
        return dict(FULL_SNAPSHOT)


def _family_names(collector) -> set[str]:
    return {family.name for family in collector.collect()}


def test_full_snapshot_emits_every_db_gauge():
    names = _family_names(_FullCollector(session_factory=None))
    assert names == {"aurora_db_gauges_scrape_ok", "aurora_outbox_unpublished_events",
                     "aurora_outbox_oldest_unpublished_age_seconds", "aurora_outbox_dead_lettered_events",
                     "aurora_kill_switch_active"}


def test_db_gauges_do_not_collide_with_static_metrics():
    collector = _FullCollector(session_factory=None)
    static = {name for name, owner in REGISTRY._names_to_collectors.items()
              if owner is not metrics._collector}   # the real DB collector (if the API registered it) is the same family set
    assert not (_family_names(collector) & static)


def test_registering_with_a_migrated_database_does_not_raise():
    registry = CollectorRegistry(auto_describe=True)
    for name, owner in list(REGISTRY._names_to_collectors.items()):
        if owner is not metrics._collector and name.startswith("aurora_"):
            try:
                registry.register(owner)
            except ValueError:
                pass   # one collector owns several names: already registered via an earlier name
    registry.register(_FullCollector(session_factory=None))   # raised DuplicateTimeseries before the fix
