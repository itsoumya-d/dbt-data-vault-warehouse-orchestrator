"""DevOps pipeline validator for cloud data-platform CI/CD rollouts (GCP/AWS/Azure).

Checks remote IaC state locking, pinned @sha256 container image digests, least-privilege
service account roles, private VPC/SDN isolation, CMEK encryption, dbt test status,
freshness SLA lag, and rollback tagging with CI-safe exit codes.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
from typing import Callable, Dict, List, Optional, Sequence, Tuple

_CLOUDS = frozenset({"gcp", "aws", "azure"})
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
_OVERPRIV = frozenset({"roles/owner", "roles/editor", "administratoraccess", "iamfullaccess", "*"})


class DevOpsPipelineError(ValueError):
    """Raised on malformed pipeline manifests, invalid bounds, or failing probes."""


@dataclass(frozen=True)
class DevOpsPipelineSpec:
    pipeline_id: str
    target_cloud: str
    terraform_remote_state_locked: bool
    container_image: str
    service_account_roles: Tuple[str, ...]
    private_vpc_only: bool
    cmek_enabled: bool
    dbt_tests_passed: bool
    max_freshness_lag_minutes: int
    observed_freshness_lag_minutes: int
    has_rollback_tag: bool


@dataclass(frozen=True)
class DevOpsPipelinePolicy:
    require_locked_state: bool = True
    require_private_vpc: bool = True
    require_cmek: bool = True
    require_rollback_tag: bool = True


@dataclass(frozen=True)
class DevOpsViolation:
    check_id: str
    detail: str
    next_step: str


@dataclass(frozen=True)
class DevOpsValidationReport:
    pipeline_id: str
    target_cloud: str
    approved: bool
    exit_code: int
    passed_checks: int
    total_checks: int
    violations: Tuple[DevOpsViolation, ...]


def _validate_spec(s: DevOpsPipelineSpec) -> None:
    if not isinstance(s, DevOpsPipelineSpec):
        raise DevOpsPipelineError("Expected a DevOpsPipelineSpec instance.")
    if not (s.pipeline_id or "").strip():
        raise DevOpsPipelineError("pipeline_id must be non-empty.")
    if not s.service_account_roles:
        raise DevOpsPipelineError("service_account_roles must be non-empty.")
    if (s.target_cloud or "").strip().lower() not in _CLOUDS:
        raise DevOpsPipelineError(f"Unsupported target_cloud '{s.target_cloud}'; expected one of {sorted(_CLOUDS)}.")
    if s.max_freshness_lag_minutes < 1 or s.observed_freshness_lag_minutes < 0:
        raise DevOpsPipelineError("Invalid freshness bounds: max >= 1, observed >= 0.")


def validate_devops_pipeline(
    spec: DevOpsPipelineSpec,
    policy: DevOpsPipelinePolicy = DevOpsPipelinePolicy(),
    freshness_probe: Optional[Callable[[DevOpsPipelineSpec], int]] = None,
) -> DevOpsValidationReport:
    """Validate a data-platform DevOps pipeline across 7 cloud delivery controls."""
    _validate_spec(spec)
    lag = spec.observed_freshness_lag_minutes
    if freshness_probe is not None:
        try:
            lag = int(freshness_probe(spec))
        except Exception as exc:
            raise DevOpsPipelineError(f"Freshness probe failed for '{spec.pipeline_id}': {exc}") from exc
        if lag < 0:
            raise DevOpsPipelineError(f"Freshness probe returned negative lag: {lag}.")

    v: List[DevOpsViolation] = []
    if policy.require_locked_state and not spec.terraform_remote_state_locked:
        v.append(DevOpsViolation("terraform_state_lock", "Remote Terraform state locking is disabled.",
                                 "Enable GCS/S3 state locking before running concurrent applies."))
    if not _DIGEST_RE.search(spec.container_image or ""):
        v.append(DevOpsViolation("pinned_container_digest", f"Unpinned image '{spec.container_image}'.",
                                 "Pin the runner container by @sha256:<64 hex> digest."))
    bad_roles = sorted({r for r in spec.service_account_roles if (r or "").strip().lower() in _OVERPRIV or "*" in (r or "")})
    if bad_roles:
        v.append(DevOpsViolation("least_privilege_sa", f"Overprivileged role(s): {bad_roles}.",
                                 "Replace owner/editor/wildcard bindings with scoped dataset and logging roles."))
    if policy.require_private_vpc and not spec.private_vpc_only:
        v.append(DevOpsViolation("private_vpc_sdn", "Pipeline allows public network egress/ingress.",
                                 "Route runners through private VPC subnet / Private Service Connect."))
    if policy.require_cmek and not spec.cmek_enabled:
        v.append(DevOpsViolation("cmek_encryption", "Dataset encryption is not CMEK-managed.",
                                 "Attach a customer-managed KMS key to staging and vault datasets."))
    if not spec.dbt_tests_passed or lag > spec.max_freshness_lag_minutes:
        v.append(DevOpsViolation("freshness_sla", f"dbt_tests_passed={spec.dbt_tests_passed}, lag={lag}/{spec.max_freshness_lag_minutes}m.",
                                 "Fix failing dbt tests and restore ingestion lag within SLA."))
    if policy.require_rollback_tag and not spec.has_rollback_tag:
        v.append(DevOpsViolation("rollback_tag", "No rollback image/release tag declared.",
                                 "Record the last known-good revision tag for instant rollback."))

    passed = 7 - len(v)
    return DevOpsValidationReport(spec.pipeline_id, spec.target_cloud.strip().lower(), len(v) == 0, 0 if not v else 1, passed, 7, tuple(v))


def validate_devops_manifest(path: Path, policy: DevOpsPipelinePolicy = DevOpsPipelinePolicy()) -> DevOpsValidationReport:
    """Load a JSON DevOps pipeline manifest and run validate_devops_pipeline."""
    if not path.exists():
        raise DevOpsPipelineError(f"Manifest file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DevOpsPipelineError(f"Invalid JSON in manifest {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise DevOpsPipelineError("Manifest JSON must be an object.")
    try:
        spec = DevOpsPipelineSpec(
            str(raw["pipeline_id"]), str(raw["target_cloud"]), bool(raw["terraform_remote_state_locked"]),
            str(raw["container_image"]), tuple(str(x) for x in raw["service_account_roles"]),
            bool(raw["private_vpc_only"]), bool(raw["cmek_enabled"]), bool(raw["dbt_tests_passed"]),
            int(raw["max_freshness_lag_minutes"]), int(raw["observed_freshness_lag_minutes"]), bool(raw["has_rollback_tag"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DevOpsPipelineError(f"Malformed manifest fields: {exc}") from exc
    return validate_devops_pipeline(spec, policy=policy)


def run_devops_pipeline_benchmark() -> Dict[str, object]:
    """Compare a naive unguarded deploy baseline against the 7-check DevOps validator."""
    ok_img = "europe-west2-docker.pkg.dev/org/etl/runner@sha256:" + "c" * 64
    def mk(pid: str, **kw: object) -> DevOpsPipelineSpec:
        base = dict(pipeline_id=pid, target_cloud="gcp", terraform_remote_state_locked=True, container_image=ok_img,
                    service_account_roles=("roles/bigquery.dataEditor",), private_vpc_only=True, cmek_enabled=True,
                    dbt_tests_passed=True, max_freshness_lag_minutes=30, observed_freshness_lag_minutes=10, has_rollback_tag=True)
        base.update(kw)
        return DevOpsPipelineSpec(**base)  # type: ignore[arg-type]

    bad = [
        mk("d01", terraform_remote_state_locked=False),
        mk("d02", container_image="gcr.io/org/etl:latest"),
        mk("d03", service_account_roles=("roles/owner",)),
        mk("d04", private_vpc_only=False),
        mk("d05", cmek_enabled=False),
        mk("d06", observed_freshness_lag_minutes=65),
        mk("d07", has_rollback_tag=False),
    ]
    blocked = [{"pipeline_id": c.pipeline_id, "checks": [x.check_id for x in r.violations]} for c in bad if not (r := validate_devops_pipeline(c)).approved]
    return {"total_bad_pipelines": len(bad), "baseline_blocked": 0, "gated_blocked": len(blocked), "blocked": blocked}


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--eval"]:
        print(json.dumps(run_devops_pipeline_benchmark(), indent=2))
        return 0
    if len(args) != 1:
        print(json.dumps({"error": "Usage: python3 -m data_vault_runtime.devops_pipeline --eval | <manifest.json>"}))
        return 2
    rep = validate_devops_manifest(Path(args[0]))
    print(json.dumps(asdict(rep), indent=2))
    return rep.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
