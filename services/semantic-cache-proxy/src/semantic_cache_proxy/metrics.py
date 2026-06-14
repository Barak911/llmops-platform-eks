"""Prometheus + OpenTelemetry instrumentation.

Metrics emitted (Prometheus scrape on /metrics):

    cache_requests_total{result, tenant_present}
        Counter. result = "hit" | "miss" | "rejected".
        tenant_present = "yes" | "no" — proves the security contract is enforced.

    cache_similarity_score_bucket
        Histogram of cosine similarity at lookup time. Useful for tuning the
        threshold: if your hit distribution clusters at 0.95+, threshold 0.92
        is too tight; if it clusters at 0.85, too loose.

    cache_phase_latency_seconds{phase}
        Histogram. phase = "embed" | "redis" | "upstream" | "total".
        Lets you say "the cache saves 99% of total latency on hits" with data.

    cache_tokens_saved_total{model}
        Counter. completion_tokens that did NOT have to be regenerated.
        The FinOps number. Multiply by per-token cost to get $ savings.

    cache_upstream_calls_total{result}
        Counter. result = "success" or "error".
        Health of the LiteLLM dependency.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from prometheus_client import Counter, Histogram

logger = logging.getLogger(__name__)

# ---------- Counters ----------

cache_requests = Counter(
    "cache_requests_total",
    "Cache lookups, partitioned by outcome and whether the tenant header was present.",
    ["result", "tenant_present"],
)

cache_upstream_calls = Counter(
    "cache_upstream_calls_total",
    "Calls forwarded to the LiteLLM upstream on cache miss.",
    ["result"],
)

cache_tokens_saved = Counter(
    "cache_tokens_saved_total",
    "completion_tokens that did not have to be regenerated. The FinOps number.",
    ["model"],
)

# ---------- Histograms ----------

cache_similarity = Histogram(
    "cache_similarity_score",
    "Cosine similarity of the best match at lookup time (hits and near-misses).",
    buckets=(0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.88, 0.90, 0.92, 0.94, 0.96, 0.98, 0.99, 1.0),
)

cache_phase_latency = Histogram(
    "cache_phase_latency_seconds",
    "Wall-clock latency by request phase.",
    ["phase"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)


@contextmanager
def time_phase(phase: str) -> Iterator[None]:
    """Context manager that records the duration of a code block into the latency histogram."""
    start = time.perf_counter()
    try:
        yield
    finally:
        cache_phase_latency.labels(phase=phase).observe(time.perf_counter() - start)
