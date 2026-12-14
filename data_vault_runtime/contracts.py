"""Declarative source data contracts, row-level quality gates, and quarantine routing."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import time
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Type, Union

from data_vault_runtime.observability import PipelineObservability, SchemaDriftResult


class DataContractError(ValueError):
    """Raised when a contract definition is invalid or strict enforcement fails."""


@dataclass(frozen=True)
class ColumnContract:
    """Typed column contract specification including bounds and domain enums."""

    name: str
    expected_type: Union[Type[Any], Tuple[Type[Any], ...]]
    required: bool = True
    nullable: bool = False
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    allowed_values: Optional[FrozenSet[Any]] = None


@dataclass(frozen=True)
class DataContractSpec:
    """Versioned source data contract with owner metadata and primary key uniqueness."""

    contract_name: str
    owner: str
    primary_key: str
    columns: Tuple[ColumnContract, ...]
    version: str = "1.0"


@dataclass(frozen=True)
class ContractViolation:
    """Single row-level contract failure with field name and clear reason."""

    row_index: int
    record_key: Optional[str]
    field_name: str
    reason: str


@dataclass(frozen=True)
class ContractEnforcementReport:
    """Execution summary separating compliant rows from quarantined contract failures."""

    contract_name: str
    version: str
    owner: str
    passed: bool
    rows_in: int
    rows_out: int
    rows_rejected: int
    elapsed_ms: float
    valid_records: Tuple[Dict[str, Any], ...]
    quarantined: Tuple[Tuple[int, str, Tuple[ContractViolation, ...]], ...]
    schema_drift: SchemaDriftResult


def _is_expected_type(value: Any, expected: Union[Type[Any], Tuple[Type[Any], ...]]) -> bool:
    types = expected if isinstance(expected, tuple) else (expected,)
    # Reject bool where int/float is required (since bool subclasses int in Python).
    if isinstance(value, bool) and bool not in types:
        return False
    return isinstance(value, types)


def _validate_contract_spec(contract: DataContractSpec) -> None:
    if not isinstance(contract.contract_name, str) or not contract.contract_name.strip():
        raise DataContractError("contract_name must be a non-empty string.")
    if not isinstance(contract.owner, str) or not contract.owner.strip():
        raise DataContractError("owner must be a non-empty string.")
    if not isinstance(contract.primary_key, str) or not contract.primary_key.strip():
        raise DataContractError("primary_key must be a non-empty string.")
    if not contract.columns:
        raise DataContractError("columns must be a non-empty tuple.")


def enforce_data_contract(
    records: Sequence[Mapping[str, Any]],
    contract: DataContractSpec,
    *,
    strict_columns: bool = False,
    fail_on_violation: bool = False,
) -> ContractEnforcementReport:
    """Enforces schema, type, bounds, and primary-key uniqueness with row conservation."""
    _validate_contract_spec(contract)
    t0 = time.perf_counter()

    expected_schema: Dict[str, Union[Type[Any], Tuple[Type[Any], ...]]] = {
        col.name: col.expected_type for col in contract.columns
    }
    row_dicts = [dict(r) for r in records]
    drift = PipelineObservability.detect_schema_drift(row_dicts, expected_schema) if row_dicts else SchemaDriftResult(
        has_drift=False, missing_fields=[], unexpected_fields=[], type_mismatches={}, message="Empty batch."
    )

    declared_names = {col.name for col in contract.columns}
    seen_pks: set[str] = set()
    valid: List[Dict[str, Any]] = []
    quarantined: List[Tuple[int, str, Tuple[ContractViolation, ...]]] = []

    for idx, rec in enumerate(row_dicts):
        violations: List[ContractViolation] = []
        raw_pk = rec.get(contract.primary_key)
        rec_key = str(raw_pk) if raw_pk is not None else ""

        if strict_columns:
            extra = sorted(k for k in rec.keys() if k not in declared_names)
            if extra:
                violations.append(ContractViolation(idx, rec_key or None, extra[0], f"unexpected columns under strict mode: {extra}"))

        for col in contract.columns:
            if col.name not in rec:
                if col.required:
                    violations.append(ContractViolation(idx, rec_key or None, col.name, "missing required column"))
                continue
            val = rec[col.name]
            if val is None:
                if not col.nullable:
                    violations.append(ContractViolation(idx, rec_key or None, col.name, "null value disallowed"))
                continue
            if not _is_expected_type(val, col.expected_type):
                violations.append(ContractViolation(idx, rec_key or None, col.name, f"expected {col.expected_type}, got {type(val).__name__}"))
                continue
            if col.allowed_values is not None and val not in col.allowed_values:
                violations.append(ContractViolation(idx, rec_key or None, col.name, f"value {val!r} outside allowed set"))
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if col.min_value is not None and val < col.min_value:
                    violations.append(ContractViolation(idx, rec_key or None, col.name, f"value {val} < min_value {col.min_value}"))
                if col.max_value is not None and val > col.max_value:
                    violations.append(ContractViolation(idx, rec_key or None, col.name, f"value {val} > max_value {col.max_value}"))

        if not rec_key:
            violations.append(ContractViolation(idx, None, contract.primary_key, "empty primary key"))
        elif rec_key in seen_pks:
            violations.append(ContractViolation(idx, rec_key, contract.primary_key, f"duplicate primary_key '{rec_key}'"))
        elif not violations:
            seen_pks.add(rec_key)

        if violations:
            quarantined.append((idx, rec_key, tuple(violations)))
        else:
            valid.append(rec)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    passed = len(quarantined) == 0 and (not strict_columns or not drift.has_drift)
    report = ContractEnforcementReport(
        contract_name=contract.contract_name,
        version=contract.version,
        owner=contract.owner,
        passed=passed,
        rows_in=len(row_dicts),
        rows_out=len(valid),
        rows_rejected=len(quarantined),
        elapsed_ms=elapsed_ms,
        valid_records=tuple(valid),
        quarantined=tuple(quarantined),
        schema_drift=drift,
    )
    if fail_on_violation and quarantined:
        raise DataContractError(f"Contract '{contract.contract_name}' violated contract on {len(quarantined)} row(s).")
    return report


def enforce_contract_from_json(json_path: Union[str, Path], contract: DataContractSpec, **kwargs: Any) -> ContractEnforcementReport:
    """Loads a JSON record list from disk and applies enforce_data_contract."""
    loc = Path(json_path)
    if not loc.is_file():
        raise DataContractError(f"Contract input file '{json_path}' does not exist.")
    try:
        payload = json.loads(loc.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DataContractError(f"Invalid contract input JSON '{json_path}': {exc}") from exc
    if not isinstance(payload, list):
        raise DataContractError(f"Contract input '{json_path}' must contain a JSON array.")
    return enforce_data_contract(payload, contract, **kwargs)
