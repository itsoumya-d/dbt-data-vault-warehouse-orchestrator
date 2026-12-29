# dbt Data Vault Warehouse Orchestrator

An automated pipeline and validation engine for Data Vault 2.0 architectures (Hubs, Links, Satellites) and dbt-compatible warehouse staging layers.

## Capabilities

- **Data Vault 2.0 Primitives**: Hub, Link, and Satellite modeling with deterministic SHA-256 hash keys and change data capture (CDC) hash diffs compatible with Snowflake and BigQuery.
- **dbt Transformation Staging**: Compiles raw transactional entity streams into staged vault models.
- **Integrity Validation**: Enforces referential integrity across Link relationships and detects attribute drift.
- **Pipeline Observability**: Real-time SLA freshness monitoring, row-count validation, anomaly alerts, and schema drift detection across incoming data batches.

## Usage

```bash
pip install -e ".[dev]"
pytest -v
```

## Source Data Contracts & Quarantine Enforcement

`enforce_data_contract` (and `enforce_contract_from_json`) evaluates versioned `DataContractSpec` definitions against incoming record batches (`ColumnContract` type, nullability, numeric `min_value`/`max_value`, `allowed_values`, `primary_key` uniqueness, and `strict_columns`), routing non-conforming rows with field-level `ContractViolation` diagnostics into `quarantined` while preserving `rows_in == rows_out + rows_rejected`.

Measured with `python3 -c "from data_vault_runtime import ColumnContract, DataContractSpec, enforce_data_contract; c=DataContractSpec('deposit_events','data-team','event_id',(ColumnContract('event_id',str),ColumnContract('tier',str,allowed_values=frozenset({'retail','charity'})),ColumnContract('amount_minor',int,min_value=1))); rows=[{'event_id':f'e-{i}','tier':'bad' if i%10==0 else 'retail','amount_minor':0 if i%20==0 else 100+i} for i in range(1000)]; r=enforce_data_contract(rows,c); print({'has_contract_enforcer':True,'rows_in':r.rows_in,'rows_out':r.rows_out,'rows_rejected':r.rows_rejected,'rows_conserved':r.rows_in==r.rows_out+r.rows_rejected,'elapsed_ms':r.elapsed_ms})"`:
- Before: `{'has_contract_enforcer': False}` (`0` per-row contract quarantine routing or numeric/enum constraint enforcement).
- After: `rows_in: 1000, rows_out: 900, rows_rejected: 100, rows_conserved: True, elapsed_ms: 2.944` (`6/6` contract tests passing in `tests/test_contracts.py`; `20/20` total tests green).

### Limits
- Validates in-memory Python record batches and local JSON arrays against declared Python types rather than compiling remote Databricks Unity Catalog or Azure Purview contract specs.

## Cloud Data-Platform DevOps Pipeline Validator (`data_vault_runtime.devops_pipeline`)

After this, platform engineers can validate GCP/AWS/Azure data-pipeline DevOps manifests across remote Terraform state locking, pinned `@sha256` container digests, least-privilege service account roles, private VPC/SDN isolation, CMEK encryption, dbt test status, freshness SLA lag, and rollback tagging with one command:

```bash
python3 -m data_vault_runtime.devops_pipeline --eval
pytest -v tests/test_devops_pipeline.py
```

Measured on the 7-case unsafe-pipeline suite (`run_devops_pipeline_benchmark`): unguarded baseline blocks **`0 / 7`** -> `validate_devops_pipeline` blocks **`7 / 7`** with actionable `next_step` errors and CI-safe exit codes (`0` approve, `1` block, `2` usage; `7 / 7` pytest tests passing).

### Validator Limits
- Evaluates declarative JSON manifests and optional injected `freshness_probe` callbacks locally without calling live GCP/AWS/Azure IAM, KMS, or BigQuery APIs.

## Verify-and-Repair Loop (`data_vault_runtime.verify_repair`)

After this, warehouse engineers can score staged Data Vault 2.0 bundles (hubs, links, satellites) against a data-driven rubric (`data_vault_runtime/rubric.json`), mechanically repair deterministic defects in at most 3 rounds with a JSONL ledger, and report non-mechanical faults for human review with one command:

```bash
python3 -m data_vault_runtime.verify_repair --eval
python3 -m data_vault_runtime.verify_repair --input bundle.json --output fixed.json --ledger repair.jsonl
```

### Rubric (`data_vault_runtime/rubric.json`, pass >= 85, max 3 rounds)

| Check ID | Weight | Threshold | Kind | Repair rule |
| --- | ---: | ---: | --- | --- |
| `schema_fields` | 20 | 1.0 | `mechanical` | Trim whitespace, normalize `hk_parents`, backfill missing `rec_src`/`load_dts` |
| `hash_keys_valid` | 25 | 1.0 | `mechanical` | Recompute `hk_hub`, `hk_link`, and `hash_diff` via `data_vault_runtime.hashing` |
| `timestamps_iso_utc` | 15 | 1.0 | `mechanical` | Normalize parseable `load_dts` to ISO-8601 UTC (`Z`); unparseable goes to `human_report` |
| `no_duplicate_keys` | 15 | 1.0 | `mechanical` | Deduplicate exact duplicate `hk_hub`, `hk_link`, `(hk_parent, hash_diff)` rows |
| `referential_integrity` | 25 | 1.0 | `human` | Orphans are reported with IDs and never guessed or deleted |

### Measured Before / After

`python3 -m data_vault_runtime.verify_repair --eval` (`n_entities=100`, `301` rows in):
- Before: score **`77.18 / 100`** (`passed: false`)
- After: score **`100.0 / 100`** (`passed: true`, `rounds: 2`, `rows_in: 301`, `rows_out: 300`, `rows_rejected: 1`, `rows_conserved: true`, `elapsed_ms: 4.449`)
- Limits: operates on local JSON bundles in memory; does not mutate live Snowflake/BigQuery tables or resolve orphan foreign keys.
