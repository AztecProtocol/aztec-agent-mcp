"""Every limit the tools enforce, in one place; `whoami` reports this mapping as it is."""

from types import MappingProxyType

LIMITS = MappingProxyType(
    {
        "read_default": 100,
        "read_max": 200,
        "message_max": 3000,
        "text_max": 600,
        "text_min_with_refs": 20,
        "refs_max": 3,
        "title_max": 60,
        "goal_max": 140,
        "reason_max": 200,
        "part_of_max": 80,
        "note_max": 300,
        "declare_window_days": 14,
        "list_days_default": 14,
        "list_days_max": 30,
        "list_pages_max": 5,
        "page_size": 200,
        "scan_pages_max": 25,
        "people_since_max": 5,
        "people_since_pages": 2,
        "people_since_seconds": 3,
    }
)
