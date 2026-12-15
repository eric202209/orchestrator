"""Enhanced Error Handling for Orchestrator

Provides intelligent error recovery, retry logic, and JSON parsing improvements.
"""

import hashlib
import json
import logging
import re
from typing import Dict, Any, Optional, Tuple
from datetime import datetime

from app.services.orchestration.validation.parsing import (
    _find_json_substring,
    _strip_markdown_fences,
    _should_skip_nested_non_plan_candidate,
    parse_planning_json_document,
)

logger = logging.getLogger(__name__)


class EnhancedErrorHandler:
    """Intelligent error handling and recovery for task execution."""

    def __init__(self, max_retries: int = 3, retry_delay: int = 60):
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.last_planning_parse_metadata: Dict[str, Any] = {}

    def _planning_parse_result(
        self,
        *,
        success: bool,
        parsed: Any,
        strategy: str,
        failure_category: Optional[str],
        serialization_normalization_applied: bool = False,
    ) -> Tuple[bool, Any, str]:
        canonical = None
        if success:
            canonical = json.dumps(
                parsed, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            )
        self.last_planning_parse_metadata = {
            "status": "accepted" if success else "rejected",
            "failure_category": failure_category,
            "serialization_normalization_applied": bool(
                serialization_normalization_applied
            ),
            "normalized_structure_type": type(parsed).__name__ if success else None,
            "normalized_structure_sha256": (
                hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                if canonical is not None
                else None
            ),
            "parser_strategy": strategy or ("strict_json" if success else "rejected"),
        }
        return success, parsed, strategy

    def attempt_json_parsing(
        self, text: str, context: str = "JSON"
    ) -> Tuple[bool, Any, str]:
        """
        Attempt to parse JSON with multiple recovery strategies.

        Returns:
            Tuple of (success, parsed_data, error_message)
        """
        self.last_planning_parse_metadata = {}
        if not text or not text.strip():
            if context == "planning":
                self.last_planning_parse_metadata = {
                    "status": "rejected",
                    "failure_category": "empty_input",
                    "serialization_normalization_applied": False,
                    "normalized_structure_type": None,
                    "normalized_structure_sha256": None,
                    "parser_strategy": "rejected",
                }
            return False, None, "Empty or whitespace-only input"

        # Strategy 1: Direct JSON parsing
        planning_document = (
            parse_planning_json_document(text) if context == "planning" else None
        )
        initial_failure_category = (
            planning_document.failure_category if planning_document else None
        )
        try:
            if planning_document is not None:
                if not planning_document.success:
                    raise json.JSONDecodeError(
                        "Invalid Planning JSON document", text, 0
                    )
                parsed = planning_document.parsed
            else:
                parsed = json.loads(text)
            if not self._should_skip_non_plan_candidate_for_planning(
                context, text, text, parsed
            ):
                strategy = ""
                if (
                    planning_document
                    and planning_document.serialization_normalization_applied
                ):
                    strategy = (
                        "Applied bounded raw-control JSON normalization; "
                        "failure_category=invalid_control_character; "
                        f"normalized_sha256={planning_document.normalized_sha256}"
                    )
                if context == "planning":
                    return self._planning_parse_result(
                        success=True,
                        parsed=parsed,
                        strategy=strategy,
                        failure_category=initial_failure_category,
                        serialization_normalization_applied=bool(
                            planning_document
                            and planning_document.serialization_normalization_applied
                        ),
                    )
                return True, parsed, strategy
        except json.JSONDecodeError as e:
            logger.debug(f"[JSON-PARSE] Strategy 1 failed: {e}")

        # Strategy 2: Clean markdown code fences
        cleaned = self._clean_markdown_fences(text)
        if cleaned != text:
            try:
                cleaned_document = (
                    parse_planning_json_document(cleaned)
                    if context == "planning"
                    else None
                )
                if cleaned_document is not None:
                    if not cleaned_document.success:
                        raise json.JSONDecodeError(
                            "Invalid Planning JSON document", cleaned, 0
                        )
                    parsed_cleaned = cleaned_document.parsed
                else:
                    parsed_cleaned = json.loads(cleaned)
                if not self._should_skip_non_plan_candidate_for_planning(
                    context, text, cleaned, parsed_cleaned
                ):
                    strategy = "Cleaned markdown fences"
                    if (
                        cleaned_document
                        and cleaned_document.serialization_normalization_applied
                    ):
                        strategy = (
                            "Cleaned markdown fences and applied bounded raw-control "
                            "JSON normalization; "
                            f"normalized_sha256={cleaned_document.normalized_sha256}"
                        )
                    if context == "planning":
                        return self._planning_parse_result(
                            success=True,
                            parsed=parsed_cleaned,
                            strategy=strategy,
                            failure_category=(
                                cleaned_document.failure_category
                                if cleaned_document
                                else initial_failure_category
                            ),
                            serialization_normalization_applied=bool(
                                cleaned_document
                                and cleaned_document.serialization_normalization_applied
                            ),
                        )
                    return True, parsed_cleaned, strategy
            except json.JSONDecodeError as e:
                logger.debug(f"[JSON-PARSE] Strategy 2 failed: {e}")
            fixed_cleaned = self._fix_common_json_errors(cleaned)
            if fixed_cleaned != cleaned:
                try:
                    parsed_fixed_cleaned = json.loads(fixed_cleaned)
                    if self._should_skip_non_plan_candidate_for_planning(
                        context, text, fixed_cleaned, parsed_fixed_cleaned
                    ):
                        logger.debug(
                            "[JSON-PARSE] Strategy 2 fixed skipped non-plan candidate"
                        )
                    else:
                        strategy = "Cleaned markdown fences and fixed common errors"
                        if context == "planning":
                            return self._planning_parse_result(
                                success=True,
                                parsed=parsed_fixed_cleaned,
                                strategy=strategy,
                                failure_category=initial_failure_category,
                            )
                        return True, parsed_fixed_cleaned, strategy
                except json.JSONDecodeError as e:
                    logger.debug(f"[JSON-PARSE] Strategy 2 fixed failed: {e}")

        # Strategy 3: Extract JSON from mixed content
        extracted = self._extract_json_from_text(text)
        if extracted:
            try:
                parsed_extracted = json.loads(extracted)
                if not _should_skip_nested_non_plan_candidate(
                    text, extracted, parsed_extracted
                ) and not self._should_skip_non_plan_candidate_for_planning(
                    context, text, extracted, parsed_extracted
                ):
                    strategy = "Extracted from mixed content"
                    if context == "planning":
                        return self._planning_parse_result(
                            success=True,
                            parsed=parsed_extracted,
                            strategy=strategy,
                            failure_category=initial_failure_category,
                        )
                    return True, parsed_extracted, strategy
            except json.JSONDecodeError as e:
                logger.debug(f"[JSON-PARSE] Strategy 3 failed: {e}")

        # Strategy 4: Fix common JSON errors
        fixed = self._fix_common_json_errors(text)
        if fixed != text:
            try:
                parsed_fixed = json.loads(fixed)
                if not self._should_skip_non_plan_candidate_for_planning(
                    context, text, fixed, parsed_fixed
                ):
                    strategy = "Fixed common errors"
                    if context == "planning":
                        return self._planning_parse_result(
                            success=True,
                            parsed=parsed_fixed,
                            strategy=strategy,
                            failure_category=initial_failure_category,
                        )
                    return True, parsed_fixed, strategy
            except json.JSONDecodeError as e:
                logger.debug(f"[JSON-PARSE] Strategy 4 failed: {e}")

        # Strategy 5: Try to find JSON array/object in text
        found = self._find_json_in_text(text)
        if found:
            # Try direct parsing first
            try:
                parsed_found = json.loads(found)
                if not _should_skip_nested_non_plan_candidate(
                    text, found, parsed_found
                ) and not self._should_skip_non_plan_candidate_for_planning(
                    context, text, found, parsed_found
                ):
                    strategy = "Found JSON in text"
                    if context == "planning":
                        return self._planning_parse_result(
                            success=True,
                            parsed=parsed_found,
                            strategy=strategy,
                            failure_category=initial_failure_category,
                        )
                    return True, parsed_found, strategy
            except json.JSONDecodeError as e:
                logger.debug(f"[JSON-PARSE] Strategy 5 direct failed: {e}")

            # If failed, try fixing errors in found JSON
            fixed = self._fix_common_json_errors(found)
            if fixed != found:
                try:
                    parsed_fixed_found = json.loads(fixed)
                    if not _should_skip_nested_non_plan_candidate(
                        text, fixed, parsed_fixed_found
                    ) and not self._should_skip_non_plan_candidate_for_planning(
                        context, text, fixed, parsed_fixed_found
                    ):
                        strategy = "Found and fixed JSON in text"
                        if context == "planning":
                            return self._planning_parse_result(
                                success=True,
                                parsed=parsed_fixed_found,
                                strategy=strategy,
                                failure_category=initial_failure_category,
                            )
                        return True, parsed_fixed_found, strategy
                except json.JSONDecodeError as e:
                    logger.debug(f"[JSON-PARSE] Strategy 5 fixed failed: {e}")

        # Strategy 6: Extract double-encoded or field-wrapped JSON payloads
        embedded = self._extract_embedded_json_payload(text)
        if embedded:
            try:
                parsed_embedded = json.loads(embedded)
                if not self._should_skip_non_plan_candidate_for_planning(
                    context, text, embedded, parsed_embedded
                ):
                    strategy = "Extracted embedded JSON payload"
                    if context == "planning":
                        return self._planning_parse_result(
                            success=True,
                            parsed=parsed_embedded,
                            strategy=strategy,
                            failure_category=initial_failure_category,
                        )
                    return True, parsed_embedded, strategy
            except json.JSONDecodeError as e:
                logger.debug(f"[JSON-PARSE] Strategy 6 direct failed: {e}")

            fixed = self._fix_common_json_errors(embedded)
            if fixed != embedded:
                try:
                    parsed_fixed_embedded = json.loads(fixed)
                    if self._should_skip_non_plan_candidate_for_planning(
                        context, text, fixed, parsed_fixed_embedded
                    ):
                        logger.debug(
                            "[JSON-PARSE] Strategy 6 fixed skipped non-plan candidate"
                        )
                    else:
                        strategy = "Extracted and fixed embedded JSON payload"
                        if context == "planning":
                            return self._planning_parse_result(
                                success=True,
                                parsed=parsed_fixed_embedded,
                                strategy=strategy,
                                failure_category=initial_failure_category,
                            )
                        return True, parsed_fixed_embedded, strategy
                except json.JSONDecodeError as e:
                    logger.debug(f"[JSON-PARSE] Strategy 6 fixed failed: {e}")

        # All strategies failed
        error_msg = f"Failed to parse {context}"
        logger.error(f"[JSON-PARSE] All strategies failed. Last attempt: {text[:200]}")
        if context == "planning":
            self._planning_parse_result(
                success=False,
                parsed=None,
                strategy=error_msg,
                failure_category=initial_failure_category or "invalid_json_structure",
            )
        return False, None, error_msg

    def _should_skip_non_plan_candidate_for_planning(
        self, context: str, source_text: str, candidate_text: str, parsed: Any
    ) -> bool:
        if context != "planning":
            return False

        source = _strip_markdown_fences(str(source_text or "")).lstrip()
        candidate = _strip_markdown_fences(str(candidate_text or "")).lstrip()
        source_looks_like_plan = source.startswith("[") or bool(
            re.search(r'"(?:step_number|commands|description)"\s*:', source[:3000])
        )
        if not source_looks_like_plan:
            return False

        if source == candidate:
            return False

        return not self._parsed_value_has_plan_shape(parsed)

    @staticmethod
    def _parsed_value_has_plan_shape(parsed: Any) -> bool:
        strong_plan_keys = {
            "step",
            "step_number",
            "commands",
            "description",
            "expected_content",
        }
        weak_plan_keys = {
            "op",
            "path",
            "file",
            "content",
        }
        if isinstance(parsed, dict):
            keys = set(parsed.keys())
            if strong_plan_keys.intersection(keys):
                return True
            return len(weak_plan_keys.intersection(keys)) >= 2
        if isinstance(parsed, list) and parsed:
            return isinstance(
                parsed[0], dict
            ) and EnhancedErrorHandler._parsed_value_has_plan_shape(parsed[0])
        return False

    def _clean_markdown_fences(self, text: str) -> str:
        """Remove markdown code fences and extract JSON."""
        if not text:
            return text

        # Remove ```json or ``` wrappers
        pattern = r"^\s*```(?:json)?\s*|\s*```$"
        cleaned = re.sub(pattern, "", text.strip())
        return cleaned

    def _extract_json_from_text(self, text: str) -> Optional[str]:
        """Extract JSON from mixed content using regex."""
        if not text:
            return None

        fenced_candidates = re.findall(
            r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE
        )
        parseable_fenced_candidates: list[tuple[str, Any]] = []
        for candidate in fenced_candidates:
            candidate = candidate.strip()
            if not candidate:
                continue
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            parseable_fenced_candidates.append((candidate, parsed))

        plan_candidates = [
            candidate
            for candidate, parsed in parseable_fenced_candidates
            if self._parsed_value_has_plan_shape(parsed)
        ]
        if plan_candidates:
            return plan_candidates[-1]
        if parseable_fenced_candidates:
            return max(parseable_fenced_candidates, key=lambda item: len(item[0]))[0]

        decoder = json.JSONDecoder()
        for start, char in enumerate(text):
            if char not in "{[":
                continue
            try:
                _, end = decoder.raw_decode(text[start:])
            except json.JSONDecodeError:
                continue
            return text[start : start + end]

        return None

    def _fix_common_json_errors(self, text: str) -> str:
        """Fix common JSON formatting errors."""
        if not text:
            return text

        fixed = text

        fixed = self._normalize_markdown_links(fixed)
        fixed = self._repair_plan_like_json_strings(fixed)

        # Fix missing commas between array/object elements
        fixed = re.sub(r"\}\s*\{", "},{", fixed)
        fixed = re.sub(r"\}\s*,?\s*\[", "},[", fixed)
        fixed = re.sub(r"\]\s*,?\s*\{", "},{", fixed)

        # Fix trailing commas (remove them)
        fixed = re.sub(r",(\s*[}\]])", r"\1", fixed)

        if fixed != text:
            logger.debug(f"[JSON-FIX] Applied {len(text) - len(fixed)} fixes")

        return fixed

    def _normalize_markdown_links(self, text: str) -> str:
        """Collapse markdown/autolink localhost artifacts back to plain URLs."""
        if not text:
            return text

        fixed = text
        fixed = re.sub(
            r"\[\]\((https?://[^)\s]+)\)<[^>]+>",
            r"\1",
            fixed,
        )
        fixed = re.sub(
            r"\[([^\]]*)\]\((https?://[^)\s]+)\)",
            r"\2",
            fixed,
        )
        fixed = re.sub(r"<(https?://[^>\s]+)>", r"\1", fixed)
        return fixed

    def _repair_plan_like_json_strings(self, text: str) -> str:
        """Repair common quote corruption in plan JSON string fields."""
        if not text:
            return text

        fixed = text

        def escape_inner_quotes(value: str) -> str:
            return re.sub(r'(?<!\\)"', r'\\"', value)

        def repair_string_field(match: re.Match[str]) -> str:
            prefix, value, suffix = match.groups()
            return prefix + escape_inner_quotes(value) + suffix

        for key in ("description", "verification", "rollback"):
            pattern = (
                rf'("{key}"\s*:\s*")'
                r"(.*?)"
                r'("(?=\s*,\s*"[A-Za-z_][A-Za-z0-9_]*"\s*:|\s*}))'
            )
            fixed = re.sub(pattern, repair_string_field, fixed, flags=re.DOTALL)

        commands_pattern = (
            r'("commands"\s*:\s*\[)(.*?)(\](?=\s*,\s*"verification"\s*:))'
        )

        def repair_commands_block(match: re.Match[str]) -> str:
            prefix, body, suffix = match.groups()
            chars = list(body)
            result: list[str] = []
            in_string = False
            escape_next = False
            i = 0
            length = len(chars)

            while i < length:
                char = chars[i]
                if not in_string:
                    result.append(char)
                    if char == '"':
                        in_string = True
                    i += 1
                    continue

                if escape_next:
                    result.append(char)
                    escape_next = False
                    i += 1
                    continue

                if char == "\\":
                    result.append(char)
                    escape_next = True
                    i += 1
                    continue

                if char == '"':
                    j = i + 1
                    while j < length and chars[j].isspace():
                        j += 1
                    if j >= length or chars[j] in ",]":
                        result.append(char)
                        in_string = False
                    else:
                        result.append('\\"')
                    i += 1
                    continue

                result.append(char)
                i += 1

            return prefix + "".join(result) + suffix

        fixed = re.sub(commands_pattern, repair_commands_block, fixed, flags=re.DOTALL)
        fixed = self._repair_ops_content_strings(fixed)
        return fixed

    def _repair_ops_content_strings(self, text: str) -> str:
        """Escape unescaped quotes inside ops[].content string values."""

        key_pattern = '"content"'
        result: list[str] = []
        cursor = 0

        while True:
            key_index = text.find(key_pattern, cursor)
            if key_index < 0:
                result.append(text[cursor:])
                break

            colon_index = text.find(":", key_index + len(key_pattern))
            if colon_index < 0:
                result.append(text[cursor:])
                break

            value_start = colon_index + 1
            while value_start < len(text) and text[value_start].isspace():
                value_start += 1

            if value_start >= len(text) or text[value_start] != '"':
                result.append(text[cursor:value_start])
                cursor = value_start
                continue

            closing_quote = self._find_plan_string_closing_quote(text, value_start)
            if closing_quote is None:
                result.append(text[cursor:])
                break

            raw_value = text[value_start + 1 : closing_quote]
            result.append(text[cursor : value_start + 1])
            result.append(re.sub(r'(?<!\\)"', r'\\"', raw_value))
            result.append('"')
            cursor = closing_quote + 1

        return "".join(result)

    @staticmethod
    def _find_plan_string_closing_quote(text: str, value_start: int) -> Optional[int]:
        escape_next = False
        idx = value_start + 1
        while idx < len(text):
            char = text[idx]
            if escape_next:
                escape_next = False
                idx += 1
                continue
            if char == "\\":
                escape_next = True
                idx += 1
                continue
            if char != '"':
                idx += 1
                continue

            next_nonspace = idx + 1
            while next_nonspace < len(text) and text[next_nonspace].isspace():
                next_nonspace += 1
            if next_nonspace >= len(text):
                return idx

            if text[next_nonspace] == "}":
                after_object = next_nonspace + 1
                while after_object < len(text) and text[after_object].isspace():
                    after_object += 1
                if after_object >= len(text) or text[after_object] in ",]":
                    return idx

            idx += 1

        return None

    def _find_json_in_text(self, text: str) -> Optional[str]:
        """Find complete JSON array or object in text."""
        if not text:
            return None

        return _find_json_substring(text)

    def _extract_embedded_json_payload(self, text: str) -> Optional[str]:
        """Recover JSON that was embedded as an escaped string inside another payload."""
        if not text:
            return None

        field_patterns = [
            r'"finalAssistantVisibleText"\s*:\s*"((?:\\.|[^"])*)"',
            r'"text"\s*:\s*"((?:\\.|[^"])*)"',
            r'"output_text"\s*:\s*"((?:\\.|[^"])*)"',
        ]
        for pattern in field_patterns:
            match = re.search(pattern, text, re.DOTALL)
            if not match:
                continue
            extracted = match.group(1)
            try:
                decoded = json.loads(f'"{extracted}"')
            except json.JSONDecodeError:
                continue
            cleaned = self._clean_markdown_fences(decoded)
            found = self._find_json_in_text(cleaned)
            if found:
                return found
            stripped = cleaned.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                return stripped

        stripped = text.strip()
        if (
            len(stripped) >= 2
            and stripped[0] == stripped[-1] == '"'
            and any(token in stripped for token in ('\\"', "\\n", "\\t"))
        ):
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError:
                return None
            cleaned = self._clean_markdown_fences(decoded)
            found = self._find_json_in_text(cleaned)
            if found:
                return found
            stripped_cleaned = cleaned.strip()
            if stripped_cleaned.startswith("{") or stripped_cleaned.startswith("["):
                return stripped_cleaned

        return None

    def should_retry(self, error: Exception, step_name: str = "step") -> bool:
        """Determine if an error should be retried."""
        error_str = str(error).lower()
        provider_classification = str(
            getattr(error, "provider_failure_classification", "") or ""
        ).lower()
        if provider_classification in {
            "provider_request_contract_rejected",
            "provider_authentication_failed",
            "provider_context_insufficient",
        }:
            logger.warning(
                "[RETRY] Typed provider rejection is retry-exempt for %s",
                step_name,
            )
            return False

        # Deterministic planning/plan contract rejections are refused before the
        # response is ever normalized, so an identical request is refused
        # identically. Retrying only re-spends provider time.
        # Deferred import: app.services.session.__init__ imports agent runtime,
        # which imports this module during package initialization.
        from app.services.session.execution_policy import (
            is_deterministic_planning_contract_failure,
        )

        if is_deterministic_planning_contract_failure(error_str):
            logger.warning(
                "[RETRY] Deterministic contract rejection is retry-exempt for %s",
                step_name,
            )
            return False

        # Don't retry certain errors
        no_retry_errors = [
            "timeout",
            "permission denied",
            "not found",
            "invalid json",
            "empty response",
            "connection refused",
        ]

        for pattern in no_retry_errors:
            if pattern in error_str:
                logger.warning(f"[RETRY] Skipping retry for: {pattern}")
                return False

        # Error text only; policy and capacity decide whether one is scheduled.
        logger.info("[RETRY] Error text does not exclude a retry for %s", step_name)
        return True

    def create_retry_error(
        self, original_error: Exception, step_name: str = "step"
    ) -> Exception:
        """Create a retry error with context."""
        return RuntimeError(
            f"{step_name} failed: {str(original_error)}. "
            f"Retry in {self.retry_delay}s"
        )


# Singleton instance for reuse
error_handler = EnhancedErrorHandler()
