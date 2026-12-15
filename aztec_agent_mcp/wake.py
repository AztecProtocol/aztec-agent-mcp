"""Waits: a watcher's long poll on `POST /mcp?wake`, authorized by watch tickets alone."""

from types import MappingProxyType

# Every number a wait, its tickets and its Slack reads go by; tests/test_server.py pins them as literals.
WAKE = MappingProxyType(
    {
        "tickets_max": 16,
        "body_max_bytes": 4096,
        "body_readers": 24,
        "body_seconds": 2,
        "hold_seconds": 25,
        "history_pages": 3,
        "head_days": 14,
        "ticket_seconds": 14_400,
        "renewal_spread_seconds": 600,
        "waits_per_label": 32,
        "waits_max": 320,
        "history_gap_seconds": 5,
        "replies_gap_seconds": 2.5,
        "replies_per_cycle": 2,
        "missed_reads": 3,
        "missed_gap_seconds": 60,
        "cache_idle_seconds": 300,
        "stopping_retry_seconds": 5,
    }
)
