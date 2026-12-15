"""Small artifact-first capture seam for one discovery contract evaluation."""

from __future__ import annotations

import base64
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
from uuid import uuid4


DISCOVERY_ACTION_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "DiscoveryAction",
    "type": "object",
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "action": {"const": "search_text"},
                "query": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action", "query", "paths"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "action": {"const": "read_file"},
                "path": {"type": "string"},
            },
            "required": ["action", "path"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"action": {"const": "stop"}},
            "required": ["action"],
            "additionalProperties": False,
        },
    ],
}

_MAX_CAPTURE_TEXT_CHARS = 100_000
_SECRET_TEXT_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(
        r"(?i)([\"']?(?:api[_-]?key|access[_-]?token|password|secret|token)"
        r"[\"']?\s*[:=]\s*[\"']?)([^\s,;}\"']+)"
    ),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, bytes):
        return {
            "encoding": "base64",
            "value": base64.b64encode(value).decode("ascii"),
        }
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _redact_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    redacted: dict[str, str] = {}
    secret_markers = ("authorization", "api-key", "apikey", "token", "secret")
    for key, value in headers.items():
        normalized_key = str(key).lower()
        redacted[str(key)] = (
            "<redacted>"
            if any(marker in normalized_key for marker in secret_markers)
            else str(value)
        )
    return redacted


def _capture_text(value: Any) -> dict[str, Any]:
    text = (
        value.decode("utf-8", errors="replace")
        if isinstance(value, bytes)
        else str(value or "")
    )
    original = text
    redacted = False
    for pattern in _SECRET_TEXT_PATTERNS:
        updated = pattern.sub(
            lambda match: (
                match.group(1) + "<redacted>"
                if match.lastindex and match.lastindex >= 1
                else "<redacted>"
            ),
            text,
        )
        redacted = redacted or updated != text
        text = updated
    truncated = len(text) > _MAX_CAPTURE_TEXT_CHARS
    retained = text[:_MAX_CAPTURE_TEXT_CHARS]
    return {
        "value": retained,
        "length": len(original),
        "sha256": hashlib.sha256(original.encode("utf-8")).hexdigest(),
        "retained_length": len(retained),
        "retained_sha256": hashlib.sha256(retained.encode("utf-8")).hexdigest(),
        "redacted": redacted,
        "truncated": truncated,
    }


class DiscoveryContractCapture:
    """Persist each discovery boundary as soon as that boundary is reached."""

    def __init__(
        self,
        path: str | Path,
        *,
        run_id: str | None = None,
        action_sequence: int = 1,
        invocation_id: str | None = None,
    ) -> None:
        self.path = Path(path)
        self.action_sequence = max(1, int(action_sequence or 1))
        self.invocation_id = (
            str(invocation_id).strip() or None if invocation_id else None
        )
        self.document: dict[str, Any] = {
            "schema_version": "phase34c5",
            "run_id": run_id or uuid4().hex,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "request": {},
            "response": {},
            "stages": {},
            "parser": {},
            "action": {},
        }
        if self.path.exists():
            try:
                self.document = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError):
                pass
        self._ensure_action_sequence()

    @classmethod
    def load(
        cls,
        path: str | Path,
        *,
        action_sequence: int = 1,
        invocation_id: str | None = None,
    ) -> "DiscoveryContractCapture":
        capture = cls(
            path,
            action_sequence=action_sequence,
            invocation_id=invocation_id,
        )
        if capture.path.exists():
            try:
                capture.document = json.loads(capture.path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError):
                pass
        capture._ensure_action_sequence()
        return capture

    @classmethod
    def from_metadata(cls, metadata: Any) -> "DiscoveryContractCapture | None":
        if not isinstance(metadata, Mapping):
            return None
        path = metadata.get("discovery_contract_capture_path")
        if not path:
            return None
        return cls.load(
            path,
            action_sequence=int(metadata.get("discovery_action_sequence") or 1),
            invocation_id=metadata.get("invocation_attempt_id"),
        )

    def _ensure_action_sequence(self) -> None:
        if self.invocation_id is not None:
            invocations = self.document.setdefault("invocations", [])
            if not isinstance(invocations, list):
                invocations = []
                self.document["invocations"] = invocations
            invocation = next(
                (
                    item
                    for item in invocations
                    if isinstance(item, dict)
                    and item.get("invocation_attempt_id") == self.invocation_id
                ),
                None,
            )
            if invocation is None:
                invocation = {
                    "invocation_attempt_id": self.invocation_id,
                    "actions": [],
                }
                invocations.append(invocation)
            actions = invocation.setdefault("actions", [])
            if not isinstance(actions, list):
                actions = []
                invocation["actions"] = actions
            while len(actions) < self.action_sequence:
                actions.append({"sequence": len(actions) + 1})
            self.document["active_invocation_attempt_id"] = self.invocation_id
            self.document["discovery_action_sequence"] = self.action_sequence
            return
        if self.action_sequence <= 1:
            return
        actions = self.document.get("actions")
        if not isinstance(actions, list):
            snapshot = {
                key: copy.deepcopy(self.document.get(key, {}))
                for key in ("request", "response", "stages", "parser", "action")
            }
            actions = [{"sequence": 1, **snapshot}]
            self.document["actions"] = actions
        while len(actions) < self.action_sequence:
            actions.append({"sequence": len(actions) + 1})
        self.document["discovery_action_sequence"] = self.action_sequence

    def _active_document(self) -> dict[str, Any]:
        if self.invocation_id is not None:
            self._ensure_action_sequence()
            invocations = self.document.get("invocations") or []
            invocation = next(
                item
                for item in invocations
                if isinstance(item, dict)
                and item.get("invocation_attempt_id") == self.invocation_id
            )
            return invocation["actions"][self.action_sequence - 1]
        if self.action_sequence <= 1:
            return self.document
        self._ensure_action_sequence()
        return self.document["actions"][self.action_sequence - 1]

    def _set_section(self, section: str, value: Any) -> None:
        self.document[section] = value
        if self.action_sequence > 1 or self.invocation_id is not None:
            self._active_document()[section] = copy.deepcopy(value)

    def _update_section(self, section: str, values: Mapping[str, Any]) -> None:
        target = self.document.setdefault(section, {})
        if not isinstance(target, dict):
            target = {}
            self.document[section] = target
        target.update(values)
        if self.action_sequence > 1 or self.invocation_id is not None:
            active = self._active_document().setdefault(section, {})
            if not isinstance(active, dict):
                active = {}
                self._active_document()[section] = active
            active.update(copy.deepcopy(dict(values)))

    def _append_error(self, value: Any) -> None:
        self.document.setdefault("errors", []).append(value)
        if self.action_sequence > 1 or self.invocation_id is not None:
            self._active_document().setdefault("errors", []).append(
                copy.deepcopy(value)
            )

    def _persist(self) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o777)
        try:
            os.chmod(parent, 0o777)
        except OSError:
            pass
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{uuid4().hex}.tmp"
        )
        payload = json.dumps(
            _json_safe(self.document), ensure_ascii=True, separators=(",", ":")
        )
        try:
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o666)
            except OSError:
                pass
        finally:
            if temporary.exists():
                temporary.unlink()

    def record_request(
        self,
        *,
        endpoint: str,
        model: str,
        backend_role: str | None,
        low_resource_single_model: bool,
        diagnostic_label: str | None,
        user_prompt: str,
        system_message: str,
        body: Mapping[str, Any],
        headers: Mapping[str, Any],
        timeout_seconds: int | float,
        adaptation_profile: str | None,
    ) -> None:
        self._set_section(
            "request",
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "endpoint": endpoint,
                "requested_model": model,
                "backend_role": backend_role,
                "low_resource_single_model": low_resource_single_model,
                "diagnostic_label": diagnostic_label,
                "canonical_user_prompt_sha256": hashlib.sha256(
                    user_prompt.encode("utf-8")
                ).hexdigest(),
                "system_message": system_message,
                "user_message": user_prompt,
                "outbound_json_body": _json_safe(body),
                "response_format": _json_safe(body.get("response_format")),
                "json_schema": _json_safe(body.get("json_schema")),
                "grammar": _json_safe(body.get("grammar")),
                "http_headers": _redact_headers(headers),
                "timeout_seconds": timeout_seconds,
                "adaptation_profile": adaptation_profile,
                "invocation_attempt_id": self.invocation_id,
                "discovery_action_sequence": self.action_sequence,
            },
        )
        self._persist()

    def record_discovery_request(
        self,
        *,
        user_prompt: str,
        diagnostic_label: str | None,
        session_id: Any,
        task_id: Any,
        task_execution_id: Any,
    ) -> None:
        """Record the provider-bound request for any discovery transport."""

        self._set_section(
            "request",
            {
                "transport": "discovery_runtime",
                "diagnostic_label": diagnostic_label,
                "session_id": session_id,
                "task_id": task_id,
                "task_execution_id": task_execution_id,
                "invocation_attempt_id": self.invocation_id,
                "discovery_action_sequence": self.action_sequence,
                "user_prompt": _capture_text(user_prompt),
                "expected_output_schema": _json_safe(DISCOVERY_ACTION_SCHEMA),
            },
        )
        self._persist()

    def record_http_response(
        self,
        *,
        status_code: int,
        raw_body: bytes,
        content_type: str | None,
    ) -> None:
        captured_body = _capture_text(raw_body)
        retained_body = captured_body["value"].encode("utf-8")
        self._set_section(
            "response",
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "http_status": status_code,
                "content_type": content_type,
                "raw_body_text": captured_body["value"],
                "raw_body_bytes_base64": base64.b64encode(retained_body).decode(
                    "ascii"
                ),
                "raw_body_sha256": captured_body["sha256"],
                "raw_body_byte_length": len(raw_body),
                "raw_body_redacted": captured_body["redacted"],
                "raw_body_truncated": captured_body["truncated"],
                "raw_response_captured": True,
            },
        )
        self._persist()

    def record_response_metadata(
        self,
        *,
        response_model: Any = None,
        finish_reason: Any = None,
        usage: Any = None,
        provider_error: Mapping[str, Any] | None = None,
    ) -> None:
        values = {
            "response_model": _json_safe(response_model),
            "finish_stop_reason": _json_safe(finish_reason),
            "usage": _json_safe(usage),
        }
        if provider_error is not None:
            values["provider_error"] = _json_safe(provider_error)
        self._update_section("response", values)
        self._persist()

    def record_provider_admission(self, *, reservation_uuid: str | None) -> None:
        """Bind the existing durable admission identity when one is available."""

        self._update_section(
            "admission",
            {
                "reservation_uuid": str(reservation_uuid) if reservation_uuid else None,
                "enforced": bool(reservation_uuid),
            },
        )
        self._persist()

    def record_openclaw_cli_response(
        self, *, stdout: Any, stderr: Any, return_code: Any
    ) -> None:
        """Retain the bounded raw CLI representation before extraction."""

        self._set_section(
            "response",
            {
                "transport": "openclaw_cli",
                "return_code": return_code,
                "raw_stdout": _capture_text(stdout),
                "raw_stderr": _capture_text(stderr),
            },
        )
        self._persist()

    def record_response_decode_failure(self, reason: str) -> None:
        self._update_section("response", {"json_decode_error": str(reason)[:500]})
        self._persist()

    def record_message_content(self, value: Any) -> None:
        self._update_section("stages", {"message_content": _json_safe(value)})
        self._persist()

    def record_extracted_content(self, value: Any) -> None:
        self._update_section("stages", {"extracted_content": _json_safe(value)})
        self._persist()

    def record_normalized_content(self, value: Any) -> None:
        self._update_section("stages", {"normalized_content": _json_safe(value)})
        self._persist()

    def record_runtime_output(self, value: Any) -> None:
        """Retain the runtime result nearest to discovery parsing."""

        self._update_section("stages", {"runtime_output": _capture_text(value)})
        self._persist()

    def record_parser_input(self, value: str) -> None:
        self._update_section("stages", {"parser_input": value})
        self._persist()

    def record_parser_result(
        self,
        *,
        success: bool,
        reason: str | None = None,
        action: str | None = None,
    ) -> None:
        self._set_section(
            "parser",
            {"success": bool(success), "reason": reason, "action": action},
        )
        self._persist()

    def record_action_result(
        self,
        *,
        validation_pass: bool,
        executable: bool,
        action: str,
        reason: str | None,
        result_count: int | None = None,
        truncated: bool | None = None,
    ) -> None:
        self._set_section(
            "action",
            {
                "validation_pass": bool(validation_pass),
                "executable": bool(executable),
                "action": action,
                "reason": reason,
                "result_count": result_count,
                "truncated": truncated,
            },
        )
        self._persist()

    def record_error(self, *, layer: str, reason: str) -> None:
        self._append_error({"layer": layer, "reason": str(reason)[:500]})
        self._persist()
