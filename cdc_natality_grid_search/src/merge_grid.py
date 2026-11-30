"""Merge every shard, choose pooled-validation winners, then evaluate all five tests."""

from __future__ import annotations

import argparse
import csv
import json
import math
import pickle
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from grid_common import MATCHING_FOLDS, STARTS, _atomic_json, matching_att, prepare_matching_split


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--prefix-dimensions", type=int, required=True)
    args = parser.parse_args()

    root = args.prepared_dir.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format_version") != 2 or manifest.get("matching_groups_n") != MATCHING_FOLDS:
        parser.error("Prepared data is not the five-fold 95/5 experiment format")
    multipliers = [float(value) for value in manifest["multipliers"]]
    if not 1 <= args.prefix_dimensions <= len(manifest["grid_fields"]):
        parser.error("--prefix-dimensions must be within the grid dimension count")
    expected_shards = len(multipliers) ** args.prefix_dimensions
    suffix_count = len(multipliers) ** (len(manifest["grid_fields"]) - args.prefix_dimensions)
    summaries: list[dict[str, Any]] = []
    missing = []
    for shard_index in range(expected_shards):
        summary_path = root / "shards" / f"prefix{args.prefix_dimensions}_shard{shard_index:08d}" / "shard_summary.json"
        if not summary_path.is_file():
            missing.append(shard_index)
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if summary.get("status") != "completed":
            raise RuntimeError(f"Shard {shard_index} is not complete.")
        signature = summary.get("signature", {})
        if signature.get("prepared_signature") != manifest["prepared_signature"]:
            raise RuntimeError(f"Shard {shard_index} belongs to another prepared data split.")
        if signature.get("prefix_dimensions") != args.prefix_dimensions:
            raise RuntimeError(f"Shard {shard_index} used another partition scheme.")
        if signature.get("starts") != list(STARTS):
            raise RuntimeError(f"Shard {shard_index} did not evaluate both starts.")
        if int(summary.get("completed_combination_count", -1)) != suffix_count:
            raise RuntimeError(f"Shard {shard_index} is missing candidate combinations.")
        summaries.append(summary)

    if missing:
        first = ", ".join(map(str, missing[:20]))
        raise SystemExit(
            f"Not merging or evaluating test: {len(missing):,}/{expected_shards:,} shards are missing. "
            f"First missing indices: {first}"
        )

    best_by_start = {}
    for start in STARTS:
        best_by_start[start] = min(
            (summary["best_by_start"][start] for summary in summaries),
            key=lambda row: (
                float(row["validation_gap_g"]),
                float(row["training_gap_g"]),
                int(row["candidate_index"]),
            ),
        )

    with (root / "llm_weights.pkl").open("rb") as stream:
        llm_weights = pickle.load(stream)
    test_models = {
        "identity_baseline": {field: 1.0 for field in manifest["grid_fields"]},
        "llm_baseline": llm_weights,
        "identity_grid_selected": best_by_start["identity"]["weights"],
        "llm_grid_selected": best_by_start["llm"]["weights"],
    }
    reference_att = float(manifest["reference_aipw_att_g"])
    test_rows = []
    for fold_index in range(MATCHING_FOLDS):
        fold_dir = root / f"fold_{fold_index + 1}"
        with (fold_dir / "test.pkl").open("rb") as stream:
            test_frame = pickle.load(stream)
        test = prepare_matching_split(f"fold_{fold_index + 1}_test", test_frame, use_ps=True)
        for name, weights in test_models.items():
            matched_att = matching_att(test, weights)
            error = matched_att - reference_att
            test_rows.append({
                "model": name,
                "fold": fold_index + 1,
                "matched_att_g": matched_att,
                "reference_aipw_att_g": reference_att,
                "error_vs_reference_aipw_g": error,
                "absolute_error_g": abs(error),
                "test_rows": int(len(test_frame)),
                "test_treated_n": int(test_frame["treatment_binary"].sum()),
            })

    with (root / "test_results_by_fold.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(test_rows[0]))
        writer.writeheader()
        writer.writerows(test_rows)

    test_summary = []
    for model in test_models:
        rows = [row for row in test_rows if row["model"] == model]
        errors = [float(row["error_vs_reference_aipw_g"]) for row in rows]
        abs_errors = [abs(value) for value in errors]
        test_summary.append({
            "model": model,
            "folds_n": len(rows),
            "mean_matched_att_g": mean(float(row["matched_att_g"]) for row in rows),
            "mean_signed_error_g": mean(errors),
            "test_rmse_vs_reference_g": math.sqrt(mean(value * value for value in errors)),
            "mean_absolute_error_g": mean(abs_errors),
            "sd_absolute_error_g": stdev(abs_errors) if len(abs_errors) > 1 else 0.0,
        })
    with (root / "test_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(test_summary[0]))
        writer.writeheader()
        writer.writerows(test_summary)

    merged = {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "reference_aipw_att_g": reference_att,
        "reference_rows": manifest["reference_counts"]["rows"],
        "matching_group_rows": manifest["reference_counts"]["matching_group_rows"],
        "grid_fields": manifest["grid_fields"],
        "multipliers": multipliers,
        "combinations_per_start": manifest["combinations_per_start"],
        "total_weight_vectors": manifest["total_weight_vectors"],
        "expected_shards": expected_shards,
        "completed_shards": len(summaries),
        "validation_aggregation": manifest["validation_aggregation"],
        "best_by_start": best_by_start,
        "test_summary": test_summary,
        "test_results_by_fold": test_rows,
        "test_used_during_search": False,
        "pseudo_ground_truth_note": "AIPW estimated on the disjoint ~95% reference partition; it is not known causal truth.",
    }
    _atomic_json(root / "grid_results.json", merged)
    with (root / "shard_winners.csv").open("w", newline="", encoding="utf-8") as stream:
        rows = [
            {
                "shard_index": summary["signature"]["shard_index"],
                "start": start,
                "validation_mean_abs_gap_g": summary["best_by_start"][start]["validation_gap_g"],
                "training_mean_abs_gap_g": summary["best_by_start"][start]["training_gap_g"],
                "candidate_index": summary["best_by_start"][start]["candidate_index"],
                "multipliers": json.dumps(summary["best_by_start"][start]["multipliers"], sort_keys=True),
            }
            for summary in summaries
            for start in STARTS
        ]
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    print(f"AIPW reference from disjoint ~95% partition: {reference_att:.3f} g")
    for row in test_summary:
        print(
            f"{row['model']}: mean ATT={row['mean_matched_att_g']:.3f} g; "
            f"test RMSE={row['test_rmse_vs_reference_g']:.3f} g; "
            f"mean absolute gap={row['mean_absolute_error_g']:.3f} g"
        )
    print(f"Results: {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
