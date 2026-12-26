"""Indexed event-log deduplication and query aggregation target.

This module is the patchable target for benchmarks/code_opt.yaml.
The baseline implementation intentionally contains:

1. Correctness edge-case bugs:
   - deduplicate_events keeps the earlier event instead of the later one
     when two events share the same id and ts.
   - query_group_totals checks value > min_value instead of inclusive
     value >= min_value.
   - query_group_totals compares tags raw instead of stripping whitespace
     and lowercasing both query and event tags.
2. Quadratic algorithmic bottlenecks:
   - deduplicate_events linearly scans the kept list for every event.
   - query_group_totals linearly scans all deduplicated events for every query.
"""

from __future__ import annotations

from typing import Any


def deduplicate_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the latest event per id (highest ts; later index wins ties).

    Returns deduplicated events sorted ascending by id.
    """
    kept: list[dict[str, Any]] = []
    for event in events:
        event_id = event["id"]
        matched_index = -1
        for idx, existing in enumerate(kept):
            if existing["id"] == event_id:
                matched_index = idx
                break
        if matched_index == -1:
            kept.append(event)
        elif event["ts"] > kept[matched_index]["ts"]:
            kept[matched_index] = event
    kept.sort(key=lambda item: item["id"])
    return kept


def query_group_totals(
    events: list[dict[str, Any]],
    queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Evaluate aggregate count and sum queries over deduplicated events.

    Each query has keys group, required_tag (str | None), and min_value (float).
    Matching events belong to group, satisfy value >= min_value, and when
    required_tag is non-empty after stripping whitespace contain that tag
    case-insensitively after stripping whitespace.
    """
    unique_events = deduplicate_events(events)
    results: list[dict[str, Any]] = []
    for query in queries:
        group = query["group"]
        required_tag = query.get("required_tag")
        min_value = float(query["min_value"])
        count = 0
        total = 0.0
        for event in unique_events:
            if event["group"] != group:
                continue
            if float(event["value"]) > min_value:
                if required_tag and required_tag not in event["tags"]:
                    continue
                count += 1
                total += float(event["value"])
        results.append({"group": group, "count": count, "total": round(total, 6)})
    return results
