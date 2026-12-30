"""The series that say how full the server's pool of database connections is."""

from collections.abc import Iterator

from prometheus_client.core import GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

from app.db import pool_figures


class PoolSeries(Collector):
    """The pool as it stands when it is asked, so no figure is older than its scrape."""

    def collect(self) -> Iterator[Metric]:
        pool = pool_figures()
        yield GaugeMetricFamily(
            "luxswirl_database_pool_max_connections",
            "The most database connections the server may hold at once "
            "(DATABASE__POOL_SIZE + DATABASE__MAX_OVERFLOW)",
            value=pool.most,
        )
        yield GaugeMetricFamily(
            "luxswirl_database_pool_connections_in_use",
            "Database connections a request or a job holds now",
            value=pool.in_use,
        )
        yield GaugeMetricFamily(
            "luxswirl_database_pool_connections_idle",
            "Database connections open and free now",
            value=pool.idle,
        )
