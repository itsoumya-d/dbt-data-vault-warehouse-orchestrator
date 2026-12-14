"""Tests for source data contracts, row quarantine routing, and conservation invariants."""
import json
import random
from pathlib import Path
import pytest

from data_vault_runtime import (
    ColumnContract,
    DataContractError,
    DataContractSpec,
    enforce_contract_from_json,
    enforce_data_contract,
)


def _sample_contract() -> DataContractSpec:
    return DataContractSpec(
        contract_name="savings_deposit_events",
        owner="data-platform",
        primary_key="event_id",
        columns=(
            ColumnContract("event_id", str, required=True, nullable=False),
            ColumnContract("account_tier", str, required=True, allowed_values=frozenset({"retail", "business", "charity"})),
            ColumnContract("amount_minor", int, required=True, min_value=1, max_value=10_000_000),
        ),
    )


def test_normal_data_contract_splits_valid_and_quarantined_rows():
    contract = _sample_contract()
    rows = [
        {"event_id": "e1", "account_tier": "retail", "amount_minor": 5000},
        {"event_id": "e2", "account_tier": "charity", "amount_minor": 25000},
        {"event_id": "e3", "account_tier": "invalid_tier", "amount_minor": 1000},
    ]
    report = enforce_data_contract(rows, contract)
    assert (report.rows_in, report.rows_out, report.rows_rejected) == (3, 2, 1)
    assert report.passed is False
    assert [r["event_id"] for r in report.valid_records] == ["e1", "e2"]
    assert report.quarantined[0][0] == 2


def test_empty_records_and_invalid_contract_definition_rejected():
    contract = _sample_contract()
    empty_res = enforce_data_contract([], contract)
    assert (empty_res.rows_in, empty_res.rows_out, empty_res.rows_rejected) == (0, 0, 0)
    assert empty_res.passed is True

    bad_contract = DataContractSpec("", "owner", "event_id", contract.columns)
    with pytest.raises(DataContractError, match="contract_name"):
        enforce_data_contract([], bad_contract)


def test_malformed_type_mismatch_bool_as_int_and_strict_columns_rejected():
    contract = _sample_contract()
    rows = [
        {"event_id": "e1", "account_tier": "retail", "amount_minor": True},
        {"event_id": "e2", "account_tier": "business", "amount_minor": 500, "extra_col": "unexpected"},
    ]
    relaxed = enforce_data_contract(rows, contract, strict_columns=False)
    assert (relaxed.rows_in, relaxed.rows_out, relaxed.rows_rejected) == (2, 1, 1)

    strict = enforce_data_contract(rows, contract, strict_columns=True)
    assert (strict.rows_in, strict.rows_out, strict.rows_rejected) == (2, 0, 2)


def test_boundary_min_max_values_and_duplicate_primary_keys():
    contract = _sample_contract()
    rows = [
        {"event_id": "min-ok", "account_tier": "retail", "amount_minor": 1},
        {"event_id": "max-ok", "account_tier": "business", "amount_minor": 10_000_000},
        {"event_id": "too-low", "account_tier": "retail", "amount_minor": 0},
        {"event_id": "too-high", "account_tier": "retail", "amount_minor": 10_000_001},
        {"event_id": "min-ok", "account_tier": "retail", "amount_minor": 100},
    ]
    report = enforce_data_contract(rows, contract)
    assert (report.rows_in, report.rows_out, report.rows_rejected) == (5, 2, 3)

    with pytest.raises(DataContractError, match="violated contract"):
        enforce_data_contract(rows, contract, fail_on_violation=True)


def test_dependency_missing_or_corrupt_json_raises_contract_error(tmp_path: Path):
    contract = _sample_contract()
    with pytest.raises(DataContractError, match="does not exist"):
        enforce_contract_from_json(tmp_path / "missing.json", contract)

    bad_json = tmp_path / "corrupt.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(DataContractError, match="Invalid contract input JSON"):
        enforce_contract_from_json(bad_json, contract)


def test_property_row_conservation_and_idempotent_replay_across_random_batches():
    rng = random.Random(202612)
    contract = _sample_contract()
    rows = []
    for i in range(150):
        rows.append(
            {
                "event_id": f"e-{i if i % 9 != 0 else max(0, i - 1)}",
                "account_tier": rng.choice(["retail", "business", "charity", "bad"]),
                "amount_minor": rng.choice([1, 500, 10_000_000, 0, -5, "NaN"]),
            }
        )
    r1 = enforce_data_contract(rows, contract)
    r2 = enforce_data_contract(rows, contract)
    assert r1.rows_in == r1.rows_out + r1.rows_rejected == 150
    assert r1.valid_records == r2.valid_records
    assert r1.quarantined == r2.quarantined
