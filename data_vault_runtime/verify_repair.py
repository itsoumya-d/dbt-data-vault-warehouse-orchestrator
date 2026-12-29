"""Rubric-driven verify-and-repair loop for staged Data Vault 2.0 bundles."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from data_vault_runtime.hashing import hash_diff, hash_key

DEFAULT_RUBRIC_PATH = Path(__file__).with_name("rubric.json")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


def load_rubric(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate rubric.json (weights must sum to 100)."""
    target = Path(path) if path is not None else DEFAULT_RUBRIC_PATH
    if not target.exists():
        raise FileNotFoundError(f"Rubric file not found: {target}")
    rubric = json.loads(target.read_text(encoding="utf-8"))
    checks = rubric.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError("Rubric must define a non-empty 'checks' list")
    total_weight = sum(int(c["weight"]) for c in checks)
    if total_weight != 100:
        raise ValueError(f"Rubric check weights must sum to 100, got {total_weight}")
    pass_score = float(rubric.get("pass_score", 85))
    if not (1 <= pass_score <= 100):
        raise ValueError(f"Rubric pass_score must be in [1, 100], got {pass_score}")
    return rubric


def _validate_bundle_shape(bundle: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    if not isinstance(bundle, dict):
        raise ValueError("Bundle must be a JSON object (dict)")
    collections = []
    for key in ("hubs", "links", "satellites"):
        val = bundle.get(key, [])
        if not isinstance(val, list):
            raise ValueError(f"Bundle key '{key}' must be a list")
        for idx, item in enumerate(val):
            if not isinstance(item, dict):
                raise ValueError(f"Bundle '{key}[{idx}]' must be an object (dict)")
        collections.append(val)
    return collections[0], collections[1], collections[2]


def _normalize_iso_utc(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if _ISO_UTC_RE.match(text):
        return text
    candidate = text.replace(" ", "T")
    if candidate.endswith("z"):
        candidate = candidate[:-1] + "+00:00"
    elif candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ratio(ok: int, total: int) -> float:
    return 1.0 if total == 0 else ok / total


def verify(bundle: Dict[str, Any], rubric: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Score a staged Data Vault bundle (0-100) using rubric.json."""
    active_rubric = rubric if rubric is not None else load_rubric()
    hubs, links, sats = _validate_bundle_shape(bundle)
    total_rows = len(hubs) + len(links) + len(sats)

    schema_ok = 0
    hash_ok = 0
    ts_ok = 0
    mech_issues: List[str] = []
    human_report: List[str] = []

    hub_keys = set()
    dup_count = 0

    for i, h in enumerate(hubs):
        bk = h.get("business_key")
        has_bk = isinstance(bk, str) and bk.strip() != ""
        has_meta = bool(str(h.get("rec_src") or "").strip()) and bool(str(h.get("load_dts") or "").strip())
        trimmed = (not isinstance(bk, str) or bk == bk.strip()) and (
            not isinstance(h.get("rec_src"), str) or h["rec_src"] == h["rec_src"].strip()
        )
        if has_bk and has_meta and trimmed:
            schema_ok += 1
        elif not has_bk:
            human_report.append(f"hub[{i}]: missing or blank business_key (non-mechanical)")
        else:
            mech_issues.append(f"hub[{i}]: schema_fields")

        if has_bk and h.get("hk_hub") == hash_key(bk):
            hash_ok += 1
        elif has_bk:
            mech_issues.append(f"hub[{i}]: hk_hub mismatch")

        dts = h.get("load_dts")
        if isinstance(dts, str) and _ISO_UTC_RE.match(dts):
            ts_ok += 1
        elif _normalize_iso_utc(dts) is not None:
            mech_issues.append(f"hub[{i}]: load_dts not ISO-8601 UTC")
        elif dts is not None and str(dts).strip() != "":
            human_report.append(f"hub[{i}]: unparseable load_dts={dts!r} (non-mechanical)")

        hk = h.get("hk_hub")
        if hk in hub_keys:
            dup_count += 1
            mech_issues.append(f"hub[{i}]: duplicate hk_hub={hk}")
        elif hk:
            hub_keys.add(hk)

    link_keys = set()
    ref_total = len(links) + len(sats)
    ref_ok = 0

    for i, lk in enumerate(links):
        parents = lk.get("hk_parents")
        has_parents = isinstance(parents, (list, tuple)) and len(parents) > 0
        has_meta = bool(str(lk.get("rec_src") or "").strip()) and bool(str(lk.get("load_dts") or "").strip())
        has_rel = isinstance(lk.get("relationship_name"), str) and lk["relationship_name"].strip() != ""
        if has_parents and has_meta and has_rel and isinstance(parents, list):
            schema_ok += 1
        elif not has_parents or not has_rel:
            human_report.append(f"link[{i}]: missing hk_parents or relationship_name (non-mechanical)")
        else:
            mech_issues.append(f"link[{i}]: schema_fields")

        if has_parents and lk.get("hk_link") == hash_key(*parents):
            hash_ok += 1
        elif has_parents:
            mech_issues.append(f"link[{i}]: hk_link mismatch")

        dts = lk.get("load_dts")
        if isinstance(dts, str) and _ISO_UTC_RE.match(dts):
            ts_ok += 1
        elif _normalize_iso_utc(dts) is not None:
            mech_issues.append(f"link[{i}]: load_dts not ISO-8601 UTC")
        elif dts is not None and str(dts).strip() != "":
            human_report.append(f"link[{i}]: unparseable load_dts={dts!r} (non-mechanical)")

        hk = lk.get("hk_link")
        if hk in link_keys:
            dup_count += 1
            mech_issues.append(f"link[{i}]: duplicate hk_link={hk}")
        elif hk:
            link_keys.add(hk)

        if has_parents and all(p in hub_keys for p in parents):
            ref_ok += 1
        elif has_parents:
            missing = [p for p in parents if p not in hub_keys]
            human_report.append(f"link[{i}]: orphan parent hub(s) {missing} (non-mechanical)")

    sat_keys = set()
    for i, s in enumerate(sats):
        attrs = s.get("attributes")
        has_attrs = isinstance(attrs, dict)
        has_meta = bool(str(s.get("rec_src") or "").strip()) and bool(str(s.get("load_dts") or "").strip())
        has_parent = isinstance(s.get("hk_parent"), str) and s["hk_parent"].strip() != ""
        if has_attrs and has_meta and has_parent:
            schema_ok += 1
        elif not has_attrs or not has_parent:
            human_report.append(f"sat[{i}]: missing hk_parent or attributes (non-mechanical)")
        else:
            mech_issues.append(f"sat[{i}]: schema_fields")

        if has_attrs and s.get("hash_diff") == hash_diff(attrs):
            hash_ok += 1
        elif has_attrs:
            mech_issues.append(f"sat[{i}]: hash_diff mismatch")

        dts = s.get("load_dts")
        if isinstance(dts, str) and _ISO_UTC_RE.match(dts):
            ts_ok += 1
        elif _normalize_iso_utc(dts) is not None:
            mech_issues.append(f"sat[{i}]: load_dts not ISO-8601 UTC")
        elif dts is not None and str(dts).strip() != "":
            human_report.append(f"sat[{i}]: unparseable load_dts={dts!r} (non-mechanical)")

        sk = (s.get("hk_parent"), s.get("hash_diff"))
        if sk in sat_keys:
            dup_count += 1
            mech_issues.append(f"sat[{i}]: duplicate (hk_parent, hash_diff)={sk[0][:8]}")
        elif sk[0] and sk[1]:
            sat_keys.add(sk)

        if has_parent and s["hk_parent"] in hub_keys:
            ref_ok += 1
        elif has_parent:
            human_report.append(f"sat[{i}]: orphan parent hub {s['hk_parent']} (non-mechanical)")

    ratios = {
        "schema_fields": _ratio(schema_ok, total_rows),
        "hash_keys_valid": _ratio(hash_ok, total_rows),
        "timestamps_iso_utc": _ratio(ts_ok, total_rows),
        "no_duplicate_keys": _ratio(total_rows - dup_count, total_rows),
        "referential_integrity": _ratio(ref_ok, ref_total),
    }

    checks_out: Dict[str, Dict[str, Any]] = {}
    score = 0.0
    for c in active_rubric["checks"]:
        cid = c["id"]
        w = float(c["weight"])
        r = ratios.get(cid, 1.0)
        pts = round(w * r, 2)
        score += pts
        checks_out[cid] = {
            "ratio": round(r, 4),
            "points": pts,
            "weight": w,
            "kind": c["kind"],
            "passed": r >= float(c["threshold"]),
        }

    score = round(score, 2)
    pass_score = float(active_rubric["pass_score"])
    return {
        "score": score,
        "pass_score": pass_score,
        "passed": score >= pass_score and len(human_report) == 0,
        "rows_in": total_rows,
        "checks": checks_out,
        "mechanical_issues": mech_issues,
        "human_report": human_report,
    }


def _apply_mechanical_fixes(bundle: Dict[str, Any]) -> Tuple[List[str], int]:
    """Fix only deterministic mechanical defects. Never touch non-mechanical faults."""
    fixes: List[str] = []
    rejected_dups = 0
    default_src = str(bundle.get("default_rec_src") or "warehouse_default").strip()
    default_dts = _normalize_iso_utc(bundle.get("default_load_dts")) or "2026-01-01T00:00:00Z"

    def fix_meta(row: Dict[str, Any], label: str) -> None:
        src = row.get("rec_src")
        if src is None or str(src).strip() == "":
            row["rec_src"] = default_src
            fixes.append(f"{label}: backfilled rec_src")
        elif isinstance(src, str) and src != src.strip():
            row["rec_src"] = src.strip()
            fixes.append(f"{label}: trimmed rec_src")
        dts = row.get("load_dts")
        if dts is None or str(dts).strip() == "":
            row["load_dts"] = default_dts
            fixes.append(f"{label}: backfilled load_dts")
        else:
            norm = _normalize_iso_utc(dts)
            if norm is not None and norm != dts:
                row["load_dts"] = norm
                fixes.append(f"{label}: normalized load_dts to UTC")

    new_hubs: List[Dict[str, Any]] = []
    seen_hubs = set()
    for i, h in enumerate(bundle.get("hubs", [])):
        if isinstance(h.get("business_key"), str) and h["business_key"] != h["business_key"].strip():
            h["business_key"] = h["business_key"].strip()
            fixes.append(f"hub[{i}]: trimmed business_key")
        fix_meta(h, f"hub[{i}]")
        bk = h.get("business_key")
        if isinstance(bk, str) and bk.strip():
            expected = hash_key(bk)
            if h.get("hk_hub") != expected:
                h["hk_hub"] = expected
                fixes.append(f"hub[{i}]: recomputed hk_hub")
        hk = h.get("hk_hub")
        if hk and hk in seen_hubs:
            rejected_dups += 1
            fixes.append(f"hub[{i}]: deduplicated hk_hub")
            continue
        if hk:
            seen_hubs.add(hk)
        new_hubs.append(h)
    bundle["hubs"] = new_hubs

    new_links: List[Dict[str, Any]] = []
    seen_links = set()
    for i, lk in enumerate(bundle.get("links", [])):
        if isinstance(lk.get("hk_parents"), tuple):
            lk["hk_parents"] = list(lk["hk_parents"])
            fixes.append(f"link[{i}]: normalized hk_parents to list")
        fix_meta(lk, f"link[{i}]")
        parents = lk.get("hk_parents")
        if isinstance(parents, list) and parents:
            expected = hash_key(*parents)
            if lk.get("hk_link") != expected:
                lk["hk_link"] = expected
                fixes.append(f"link[{i}]: recomputed hk_link")
        hk = lk.get("hk_link")
        if hk and hk in seen_links:
            rejected_dups += 1
            fixes.append(f"link[{i}]: deduplicated hk_link")
            continue
        if hk:
            seen_links.add(hk)
        new_links.append(lk)
    bundle["links"] = new_links

    new_sats: List[Dict[str, Any]] = []
    seen_sats = set()
    for i, s in enumerate(bundle.get("satellites", [])):
        fix_meta(s, f"sat[{i}]")
        attrs = s.get("attributes")
        if isinstance(attrs, dict):
            expected = hash_diff(attrs)
            if s.get("hash_diff") != expected:
                s["hash_diff"] = expected
                fixes.append(f"sat[{i}]: recomputed hash_diff")
        sk = (s.get("hk_parent"), s.get("hash_diff"))
        if sk[0] and sk[1] and sk in seen_sats:
            rejected_dups += 1
            fixes.append(f"sat[{i}]: deduplicated satellite")
            continue
        if sk[0] and sk[1]:
            seen_sats.add(sk)
        new_sats.append(s)
    bundle["satellites"] = new_sats

    return fixes, rejected_dups


def repair(
    bundle: Dict[str, Any],
    rubric: Optional[Dict[str, Any]] = None,
    ledger_path: Optional[Path] = None,
    max_rounds: int = 3,
) -> Dict[str, Any]:
    """Run mechanical-only repair loop (at most 3 rounds), appending one JSONL line per round."""
    active_rubric = rubric if rubric is not None else load_rubric()
    cap = max(1, min(int(max_rounds), int(active_rubric.get("max_rounds", 3)), 3))
    work = copy.deepcopy(bundle)
    hubs, links, sats = _validate_bundle_shape(work)
    rows_in = len(hubs) + len(links) + len(sats)
    total_rejected = 0
    ledger: List[Dict[str, Any]] = []

    current = verify(work, active_rubric)
    for round_idx in range(1, cap + 1):
        before_score = current["score"]
        fixes, rejected = _apply_mechanical_fixes(work)
        total_rejected += rejected
        current = verify(work, active_rubric)
        rows_out = current["rows_in"]
        entry = {
            "round": round_idx,
            "score_before": before_score,
            "score_after": current["score"],
            "fixes_applied": len(fixes),
            "fix_details": fixes,
            "human_report": current["human_report"],
            "rows_in": rows_in,
            "rows_out": rows_out,
            "rows_rejected": total_rejected,
            "rows_conserved": rows_in == rows_out + total_rejected,
            "passed": current["passed"],
        }
        ledger.append(entry)
        if not fixes:
            break

    if ledger_path is not None:
        lp = Path(ledger_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        with lp.open("a", encoding="utf-8") as fh:
            for entry in ledger:
                fh.write(json.dumps(entry) + "\n")

    return {
        "bundle": work,
        "report": current,
        "ledger": ledger,
        "rows_in": rows_in,
        "rows_out": current["rows_in"],
        "rows_rejected": total_rejected,
        "rows_conserved": rows_in == current["rows_in"] + total_rejected,
    }


def run_benchmark(n_entities: int = 100) -> Dict[str, Any]:
    """Measure before/after rubric score, row conservation, and runtime on N entities."""
    hubs, links, sats = [], [], []
    for i in range(n_entities):
        bk = f"CUST-{i}"
        hk = hash_key(bk)
        hubs.append({"hk_hub": "bad" if i % 5 == 0 else hk, "business_key": f" {bk} " if i % 4 == 0 else bk, "load_dts": "2026-12-01 10:00:00", "rec_src": "" if i % 3 == 0 else "crm"})
        links.append({"hk_link": hash_key(hk), "hk_parents": [hk], "relationship_name": "self", "load_dts": "2026-12-01T10:00:00Z", "rec_src": "crm"})
        attrs = {"tier": "gold" if i % 2 == 0 else "silver"}
        sats.append({"hk_parent": hk, "hash_diff": "stale" if i % 5 == 0 else hash_diff(attrs), "attributes": attrs, "load_dts": "2026-12-01 10:00:00", "rec_src": "crm"})
    hubs.append(copy.deepcopy(hubs[0]))
    bundle = {"default_rec_src": "crm", "default_load_dts": "2026-12-01T10:00:00Z", "hubs": hubs, "links": links, "satellites": sats}

    t0 = time.perf_counter()
    before = verify(bundle)
    result = repair(bundle)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "n_entities": n_entities,
        "score_before": before["score"],
        "score_after": result["report"]["score"],
        "passed": result["report"]["passed"],
        "rounds": len(result["ledger"]),
        "rows_in": result["rows_in"],
        "rows_out": result["rows_out"],
        "rows_rejected": result["rows_rejected"],
        "rows_conserved": result["rows_conserved"],
        "elapsed_ms": elapsed_ms,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify and mechanically repair staged Data Vault bundles.")
    parser.add_argument("--input", type=Path, help="Input vault bundle JSON file")
    parser.add_argument("--output", type=Path, help="Optional path to write repaired bundle JSON")
    parser.add_argument("--ledger", type=Path, help="Optional path to append JSONL repair ledger")
    parser.add_argument("--rubric", type=Path, default=None, help="Optional custom rubric.json path")
    parser.add_argument("--eval", action="store_true", help="Run built-in before/after benchmark")
    args = parser.parse_args(argv)

    if args.eval:
        print(json.dumps(run_benchmark(), indent=2))
        return 0
    if not args.input:
        parser.error("Provide --input <bundle.json> or --eval")
    bundle = json.loads(args.input.read_text(encoding="utf-8"))
    rubric = load_rubric(args.rubric)
    result = repair(bundle, rubric=rubric, ledger_path=args.ledger)
    if args.output:
        args.output.write_text(json.dumps(result["bundle"], indent=2), encoding="utf-8")
    summary = {k: v for k, v in result.items() if k != "bundle"}
    print(json.dumps(summary, indent=2))
    return 0 if result["report"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
