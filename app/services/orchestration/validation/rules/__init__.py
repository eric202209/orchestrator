"""Validator rule modules.

`core_*` modules own `core_invariant` rules (structural boundaries that hold
regardless of workload); `contract_*` modules own `workload_contract` rules
(reusable, workload-family-scoped checks). Runtime callers reach them only
through `validation/validator.py`.
"""

from __future__ import annotations
