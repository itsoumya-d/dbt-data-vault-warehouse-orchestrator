"""Tests for rubric-driven verify-and-repair loop."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from data_vault_runtime.hashing import hash_diff, hash_key
from data_vault_runtime.verify_repair import load_rubric, repair, run_benchmark, verify


def _clean_bundle() -> dict:
    hk_a = hash_key("CUST-1")
    hk_b = hash_key("ORD-1")
    attrs = {"tier": "gold", "region": "APAC"}
    return {
        "default_rec_src": "crm",
        "default_load_dts": "2026-12-01T10:00:00Z",
        "hubs": [
            {"hk_hub": hk_a, "business_key": "CUST-1", "load_dts": "2026-12-01T10:00:00Z", "rec_src": "crm"},
            {"hk_hub": hk_b, "business_key": "ORD-1", "load_dts": "2026-12-01T10:00:00Z", "rec_src": "oms"},
        ],
        "links": [
            {
                "hk_link": hash_key(hk_a, hk_b),
                "hk_parents": [hk_a, hk_b],
                "relationship_name": "customer_order",
                "load_dts": "2026-12-01T10:00:00Z",
                "rec_src": "oms",
            }
        ],
        "satellites": [
            {
                "hk_parent": hk_a,
                "hash_diff": hash_diff(attrs),
                "attributes": attrs,
                "load_dts": "2026-12-01T10:00:00Z",
                "rec_src": "crm",
            }
        ],
    }


def test_valid_bundle_passes_100() -> None:
    report = verify(_clean_bundle())
    assert report["score"] == 100.0
    assert report["passed"] is True
    assert report["human_report"] == []
    assert report["mechanical_issues"] == []


def test_broken_fixture_repairs_to_pass(tmp_path: Path) -> None:
    bundle = _clean_bundle()
    bundle["hubs"][0]["business_key"] = " CUST-1 "
    bundle["hubs"][0]["hk_hub"] = "wrong-hash"
    bundle["hubs"][0]["rec_src"] = ""
    bundle["hubs"][0]["load_dts"] = "2026-12-01 10:00:00"
    bundle["hubs"].append(copy.deepcopy(bundle["hubs"][1]))  # duplicate hub
    bundle["links"][0]["hk_link"] = "bad-link-hash"
    bundle["satellites"][0]["hash_diff"] = "stale-diff"

    before = verify(bundle)
    assert before["score"] < 85
    assert before["passed"] is False

    ledger_file = tmp_path / "repair.jsonl"
    result = repair(bundle, ledger_path=ledger_file)
    assert result["report"]["score"] == 100.0
    assert result["report"]["passed"] is True
    assert result["rows_in"] == 5
    assert result["rows_out"] == 4
    assert result["rows_rejected"] == 1
    assert result["rows_conserved"] is True

    lines = [json.loads(line) for line in ledger_file.read_text(encoding="utf-8").splitlines()]
    assert 1 <= len(lines) <= 3
    assert lines[0]["score_before"] == before["score"]
    assert lines[-1]["score_after"] == 100.0
    assert all(entry["rows_conserved"] is True for entry in lines)


def test_non_mechanical_orphan_reported_and_untouched() -> None:
    bundle = _clean_bundle()
    orphan_hk = hash_key("GHOST-999")
    bundle["links"].append(
        {
            "hk_link": hash_key(orphan_hk),
            "hk_parents": [orphan_hk],
            "relationship_name": "orphan_rel",
            "load_dts": "2026-12-01T10:00:00Z",
            "rec_src": "crm",
        }
    )
    bundle["satellites"].append(
        {
            "hk_parent": orphan_hk,
            "hash_diff": hash_diff({"flag": 1}),
            "attributes": {"flag": 1},
            "load_dts": "2026-12-01T10:00:00Z",
            "rec_src": "crm",
        }
    )
    result = repair(bundle)
    assert result["report"]["passed"] is False
    assert result["report"]["checks"]["referential_integrity"]["ratio"] < 1.0
    assert len(result["bundle"]["links"]) == 2
    assert len(result["bundle"]["satellites"]) == 2
    assert any("orphan parent hub" in msg and orphan_hk in msg for msg in result["report"]["human_report"])


def test_non_mechanical_bad_timestamp_reported() -> None:
    bundle = _clean_bundle()
    bundle["hubs"][0]["load_dts"] = "not-a-date"
    result = repair(bundle)
    assert result["bundle"]["hubs"][0]["load_dts"] == "not-a-date"
    assert any("unparseable load_dts" in msg for msg in result["report"]["human_report"])


def test_empty_and_malformed_inputs() -> None:
    empty_report = verify({})
    assert empty_report["score"] == 100.0
    assert empty_report["rows_in"] == 0

    with pytest.raises(ValueError, match="dict"):
        verify(["not", "a", "dict"])  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="list"):
        verify({"hubs": "not-a-list"})


def test_missing_rubric_file_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Rubric file not found"):
        load_rubric(tmp_path / "does_not_exist.json")


def test_max_rounds_capped_at_three() -> None:
    bundle = _clean_bundle()
    bundle["hubs"][0]["hk_hub"] = "bad"
    result = repair(bundle, max_rounds=10)
    assert 1 <= len(result["ledger"]) <= 3


def test_row_conservation_and_idempotence_property() -> None:
    bundle = _clean_bundle()
    original_snapshot = copy.deepcopy(bundle)
    bundle["hubs"][0]["rec_src"] = ""
    bundle["hubs"].append(copy.deepcopy(bundle["hubs"][0]))
    first = repair(bundle)
    second = repair(first["bundle"])

    assert first["rows_in"] == first["rows_out"] + first["rows_rejected"]
    assert first["rows_conserved"] is True
    assert second["bundle"] == first["bundle"]
    assert second["report"]["score"] == first["report"]["score"]
    assert _clean_bundle() == original_snapshot

    bench = run_benchmark(n_entities=20)
    assert bench["rows_conserved"] is True
    assert bench["score_after"] > bench["score_before"]
