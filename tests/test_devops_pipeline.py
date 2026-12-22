"""Tests for cloud data-platform DevOps pipeline validator."""
from pathlib import Path
import json
import pytest

from data_vault_runtime.devops_pipeline import (
    DevOpsPipelineError,
    DevOpsPipelinePolicy,
    DevOpsPipelineSpec,
    main,
    run_devops_pipeline_benchmark,
    validate_devops_manifest,
    validate_devops_pipeline,
)

PINNED = "europe-west2-docker.pkg.dev/org/etl/runner@sha256:" + "c" * 64


def _clean_spec(**overrides) -> DevOpsPipelineSpec:
    base = dict(
        pipeline_id="dv-prod-01",
        target_cloud="gcp",
        terraform_remote_state_locked=True,
        container_image=PINNED,
        service_account_roles=("roles/bigquery.dataEditor", "roles/logging.logWriter"),
        private_vpc_only=True,
        cmek_enabled=True,
        dbt_tests_passed=True,
        max_freshness_lag_minutes=30,
        observed_freshness_lag_minutes=12,
        has_rollback_tag=True,
    )
    base.update(overrides)
    return DevOpsPipelineSpec(**base)


def test_normal_clean_pipeline_passes():
    res = validate_devops_pipeline(_clean_spec())
    assert res.approved is True
    assert res.exit_code == 0
    assert res.passed_checks == res.total_checks == 7
    assert res.violations == ()


def test_empty_pipeline_id_and_empty_roles_rejected():
    with pytest.raises(DevOpsPipelineError, match="pipeline_id"):
        validate_devops_pipeline(_clean_spec(pipeline_id="   "))
    with pytest.raises(DevOpsPipelineError, match="service_account_roles"):
        validate_devops_pipeline(_clean_spec(service_account_roles=()))


def test_malformed_cloud_and_negative_lag_rejected():
    with pytest.raises(DevOpsPipelineError, match="target_cloud"):
        validate_devops_pipeline(_clean_spec(target_cloud="hetzner"))
    with pytest.raises(DevOpsPipelineError, match="freshness"):
        validate_devops_pipeline(_clean_spec(observed_freshness_lag_minutes=-5))
    with pytest.raises(DevOpsPipelineError, match="freshness"):
        validate_devops_pipeline(_clean_spec(max_freshness_lag_minutes=0))


def test_boundary_exact_freshness_sla():
    at_limit = _clean_spec(observed_freshness_lag_minutes=30, max_freshness_lag_minutes=30)
    assert validate_devops_pipeline(at_limit).approved is True

    one_over = _clean_spec(observed_freshness_lag_minutes=31, max_freshness_lag_minutes=30)
    res = validate_devops_pipeline(one_over)
    assert res.approved is False
    assert res.exit_code == 1
    assert any(v.check_id == "freshness_sla" and v.next_step for v in res.violations)


def test_dependency_failure_missing_or_bad_manifest(tmp_path: Path):
    with pytest.raises(DevOpsPipelineError, match="not found"):
        validate_devops_manifest(tmp_path / "missing.json")

    bad = tmp_path / "bad.json"
    bad.write_text("{broken", encoding="utf-8")
    with pytest.raises(DevOpsPipelineError, match="Invalid JSON"):
        validate_devops_manifest(bad)

    def failing_probe(_spec: DevOpsPipelineSpec) -> int:
        raise TimeoutError("BigQuery metadata API timed out")

    with pytest.raises(DevOpsPipelineError, match="Freshness probe failed.*timed out"):
        validate_devops_pipeline(_clean_spec(), freshness_probe=failing_probe)


def test_security_iac_network_and_rollback_violations():
    bad = _clean_spec(
        terraform_remote_state_locked=False,
        container_image="gcr.io/org/etl:latest",
        service_account_roles=("roles/owner",),
        private_vpc_only=False,
        cmek_enabled=False,
        dbt_tests_passed=False,
        has_rollback_tag=False,
    )
    res = validate_devops_pipeline(bad)
    assert res.approved is False
    assert res.exit_code == 1
    assert res.passed_checks == 0
    assert len(res.violations) == 7


def test_property_cli_exit_codes_and_benchmark_beats_baseline(tmp_path: Path, capsys):
    bench = run_devops_pipeline_benchmark()
    assert bench["total_bad_pipelines"] == 7
    assert bench["baseline_blocked"] == 0
    assert bench["gated_blocked"] == 7
    assert main(["--eval"]) == 0
    assert json.loads(capsys.readouterr().out)["gated_blocked"] == 7

    ok_file = tmp_path / "ok.json"
    ok_file.write_text(json.dumps(_clean_spec().__dict__), encoding="utf-8")
    assert main([str(ok_file)]) == 0

    fail_file = tmp_path / "fail.json"
    fail_file.write_text(json.dumps(_clean_spec(private_vpc_only=False).__dict__), encoding="utf-8")
    assert main([str(fail_file)]) == 1
    assert validate_devops_pipeline(_clean_spec(), policy=DevOpsPipelinePolicy(require_cmek=False)).approved is True
