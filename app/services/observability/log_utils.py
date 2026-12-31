"""Removes repeated log entries."""

from typing import Any, Dict, List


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
