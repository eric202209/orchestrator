"""Log Sorting and Deduplication Utilities

Provides utilities for sorting, deduplicating, and formatting log entries.
"""

from typing import List, Dict, Any, Optional
from datetime import datetime
import json


def parse_log_timestamp(timestamp_str: str) -> datetime:
    """
    Parse log timestamp string to datetime object

    Args:
        timestamp_str: ISO format timestamp string

    Returns:
        Parsed datetime object
    """
    # Handle various formats
    formats = [
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
    ]

    for fmt in formats:
        try:
            return datetime.strptime(
                timestamp_str.replace("Z", "+0000").rstrip("+0000"),
                fmt.replace("Z", "").rstrip("."),
            )
        except ValueError:
            continue

    # Fallback: try fromisoformat
    try:
        return datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
    except:
        return datetime.utcnow()


def sort_logs(
    logs: List[Dict[str, Any]], order: str = "asc", deduplicate: bool = True
) -> List[Dict[str, Any]]:
    """
    Sort and optionally deduplicate log entries

    Args:
        logs: List of log entries
        order: "asc" for oldest first, "desc" for newest first
        deduplicate: Remove duplicate log entries

    Returns:
        Sorted (and optionally deduplicated) list of logs
    """
    if not logs:
        return logs

    # Sort by timestamp
    logs_sorted = sorted(
        logs,
        key=lambda x: parse_log_timestamp(x.get("timestamp", "")),
        reverse=(order == "desc"),
    )

    if deduplicate:
        logs_sorted = deduplicate_logs(logs_sorted)

    return logs_sorted


def deduplicate_logs(logs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Remove duplicate log entries based on timestamp and message

    Args:
        logs: List of log entries

    Returns:
        Deduplicated list of logs
    """
    seen = set()
    unique_logs = []

    for log in logs:
        # Create a unique key from timestamp and message
        key = (log.get("timestamp", ""), log.get("message", ""), log.get("level", ""))

        if key not in seen:
            seen.add(key)
            unique_logs.append(log)

    return unique_logs


def format_log_entry(log: Dict[str, Any], include_time: bool = True) -> str:
    """
    Format a single log entry for display

    Args:
        log: Log entry dictionary
        include_time: Include timestamp in output

    Returns:
        Formatted log string
    """
    timestamp = log.get("timestamp", "")
    level = log.get("level", "INFO")
    message = log.get("message", "")

    if include_time:
        try:
            dt = parse_log_timestamp(timestamp)
            time_str = dt.strftime("%m/%d/%Y, %I:%M:%S %p")
        except:
            time_str = timestamp[:19] if len(timestamp) > 19 else timestamp

        return f"{time_str}[{level}]{message}"
    else:
        return f"[{level}]{message}"
