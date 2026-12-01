"""Run fixed CDC matching baselines on each complete disjoint 1% group."""

from __future__ import annotations

import argparse
import json
import math
import pickle
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from grid_common import MATCHING_FOLDS, _atomic_json
from run_baseline_comparison import (
    evaluate_method,
    prepare_split,
    read_weight_sets,
    write_rows,
)


def load_full_group(fold_dir: Path):
    """Reassemble a 1% group from its saved 60/20/20 frame files."""
    import pandas as pd

    pieces = []
    for split in ("train", "validation"):
        with (fold_dir / f"{split}.pkl").open("rb") as stream:
            saved = pickle.load(stream)
        pieces.append(saved["frame"])
    with (fold_dir / "test.pkl").open("rb") as stream:
        pieces.append(pickle.load(stream))
    return pd.concat(pieces, ignore_index=True)


def make_method_names(weight_sets: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    methods = [
        "identity_covariates_only",
        "pca_covariates_only",
        "propensity_score_logit",
        "identity_ps_augmented",
        "pca_ps_augmented",
    ]
    labels: dict[str, str] = {}
    for label in weight_sets:
        safe_label = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower()
        labels[label] = safe_label
        methods.extend([
            f"llm_{safe_label}_covariates_only",
            f"llm_{safe_label}_column_normalized_sensitivity",
            f"llm_{safe_label}_ps_augmented",
        ])
    return methods, labels


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--llm-weights",
        action="append",
        default=[],
        metavar="LABEL=JSON_PATH",
        help="Named 12-score LLM weight file; repeat once per prompt variant.",
    )
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")

    root = args.prepared_dir.resolve()
    output = args.output_dir.resolve()
    if output.exists():
        parser.error(f"Output directory already exists: {output}")
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format_version") != 2 or manifest.get("matching_groups_n") != MATCHING_FOLDS:
        parser.error("Prepared data is not the five-group 95/5 experiment format")

    reference_att = float(manifest["reference_aipw_att_g"])
    try:
        weight_sets = read_weight_sets(args.llm_weights, manifest["starting_weights"])
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    methods, safe_labels = make_method_names(weight_sets)

    output.mkdir(parents=True)
    rows: list[dict[str, Any]] = []
    group_counts = []
    for fold in range(1, MATCHING_FOLDS + 1):
        frame = load_full_group(root / f"fold_{fold}")
        expected_rows = int(manifest["reference_counts"]["matching_group_rows"][fold - 1])
        expected_treated = int(manifest["reference_counts"]["matching_group_treated"][fold - 1])
        observed_treated = int(frame["treatment_binary"].sum())
        if len(frame) != expected_rows or observed_treated != expected_treated:
            raise RuntimeError(
                f"Fold {fold} reconstruction count mismatch: "
                f"rows {len(frame):,}/{expected_rows:,}; "
                f"treated {observed_treated:,}/{expected_treated:,}."
            )

        prepared = prepare_split(frame, weight_sets)
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            fold_rows = list(pool.map(
                lambda method: evaluate_method(prepared, method, reference_att, fold, "full_group"),
                methods,
            ))
        rows.extend(fold_rows)
        group_counts.append({
            "fold": fold,
            "rows": int(len(frame)),
            "treated": observed_treated,
            "controls": int(len(frame) - observed_treated),
        })
        print(
            f"Finished full 1% group {fold}/{MATCHING_FOLDS}: "
            f"{len(frame):,} rows, {observed_treated:,} treated.",
            flush=True,
        )
        del prepared, frame

    write_rows(output / "full_group_results_by_fold.csv", rows)
    summaries = []
    for method in methods:
        method_rows = [row for row in rows if row["method"] == method]
        errors = [float(row["error_vs_reference_aipw_g"]) for row in method_rows]
        absolute_errors = [abs(error) for error in errors]
        treated_total = sum(int(row["treated_n"]) for row in method_rows)
        pooled_att = sum(
            float(row["matched_att_g"]) * int(row["treated_n"]) for row in method_rows
        ) / treated_total
        summaries.append({
            "method": method,
            "groups_n": len(method_rows),
            "rows_total": sum(int(row["rows_n"]) for row in method_rows),
            "treated_total": treated_total,
            "treated_weighted_pooled_matched_att_g": pooled_att,
            "reference_aipw_att_g": reference_att,
            "absolute_gap_of_pooled_att_g": abs(pooled_att - reference_att),
            "rmse_across_group_gaps_g": math.sqrt(mean(error * error for error in errors)),
            "mean_absolute_group_gap_g": mean(absolute_errors),
            "sd_absolute_group_gap_g": stdev(absolute_errors) if len(absolute_errors) > 1 else 0.0,
            "mean_max_abs_smd_after": mean(
                float(row["max_abs_smd_after"]) for row in method_rows
            ),
        })
    write_rows(output / "full_group_summary.csv", summaries)

    _atomic_json(output / "full_group_metadata.json", {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "prepared_dir": str(root),
        "reference_aipw_att_g": reference_att,
        "reference_rows": int(manifest["reference_counts"]["rows"]),
        "groups": group_counts,
        "matching_design": "Five disjoint complete ~1% groups; no 60/20/20 subdivision for this fixed-method analysis.",
        "fixed_methods": methods,
        "llm_weight_sets": weight_sets,
        "test_note": "This analysis evaluates fixed methods on the full matching pool; it does not read grid-search results or provide a held-out test of selected grid weights.",
    })

    print(f"AIPW reference: {reference_att:.3f} g", flush=True)
    print("METHOD | POOLED ATT (g) | GAP (g) | GROUP RMSE (g) | MEAN MAX SMD", flush=True)
    for row in sorted(summaries, key=lambda item: item["rmse_across_group_gaps_g"]):
        print(
            f"{row['method']} | {row['treated_weighted_pooled_matched_att_g']:.3f} | "
            f"{row['absolute_gap_of_pooled_att_g']:.3f} | "
            f"{row['rmse_across_group_gaps_g']:.3f} | {row['mean_max_abs_smd_after']:.3f}",
            flush=True,
        )
    print(f"Full-group baseline outputs: {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
