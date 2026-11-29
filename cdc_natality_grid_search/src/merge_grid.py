"""Merge all shards, select each validation winner, then evaluate test once."""

from __future__ import annotations

import argparse
import csv
import json
import pickle
from pathlib import Path
from typing import Any

from grid_common import STARTS, _atomic_json, matching_att, prepare_matching_split


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--prefix-dimensions", type=int, required=True)
    args = parser.parse_args()

    root = args.prepared_dir.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    multipliers = [float(value) for value in manifest["multipliers"]]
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
    with (root / "test_sample.pkl").open("rb") as stream:
        test_frame = pickle.load(stream)
    test = prepare_matching_split("test", test_frame, use_ps=True)
    test_models = {
        "identity_baseline": {field: 1.0 for field in manifest["grid_fields"]},
        "llm_baseline": llm_weights,
        "identity_grid_selected": best_by_start["identity"]["weights"],
        "llm_grid_selected": best_by_start["llm"]["weights"],
    }
    reference_att = float(manifest["reference_aipw_att_g"])
    test_rows = []
    for name, weights in test_models.items():
        matched_att = matching_att(test, weights)
        error = matched_att - reference_att
        test_rows.append({
            "model": name,
            "matched_att_g": matched_att,
            "reference_aipw_att_g": reference_att,
            "error_vs_reference_aipw_g": error,
            "absolute_error_g": abs(error),
            "test_rows": int(len(test_frame)),
            "test_treated_n": int(test_frame["treatment_binary"].sum()),
        })
    with (root / "test_results.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(test_rows[0]))
        writer.writeheader()
        writer.writerows(test_rows)

    merged = {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "reference_aipw_att_g": reference_att,
        "grid_fields": manifest["grid_fields"],
        "multipliers": multipliers,
        "combinations_per_start": manifest["combinations_per_start"],
        "total_weight_vectors": manifest["total_weight_vectors"],
        "expected_shards": expected_shards,
        "completed_shards": len(summaries),
        "best_by_start": best_by_start,
        "test_results": test_rows,
        "test_used_during_search": False,
        "pseudo_ground_truth_note": "AIPW estimated from the disjoint reference partition; it is not known causal truth.",
    }
    _atomic_json(root / "grid_results.json", merged)
    with (root / "shard_winners.csv").open("w", newline="", encoding="utf-8") as stream:
        rows = [
            {
                "shard_index": summary["signature"]["shard_index"],
                "start": start,
                "validation_gap_g": summary["best_by_start"][start]["validation_gap_g"],
                "training_gap_g": summary["best_by_start"][start]["training_gap_g"],
                "candidate_index": summary["best_by_start"][start]["candidate_index"],
                "multipliers": json.dumps(summary["best_by_start"][start]["multipliers"], sort_keys=True),
            }
            for summary in summaries
            for start in STARTS
        ]
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    print(f"AIPW reference from disjoint 80% partition: {reference_att:.3f} g")
    for row in test_rows:
        print(
            f"{row['model']}: matched ATT={row['matched_att_g']:.3f} g; "
            f"absolute gap={row['absolute_error_g']:.3f} g"
        )
    print(f"Results: {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
