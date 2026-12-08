"""Prepare a 95% AIPW reference and five disjoint 1% matching samples."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from grid_common import (
    DEFAULT_INPUT,
    DEFAULT_WEIGHTS,
    FIELD_ORDER,
    MATCHING_FOLDS,
    MULTIPLIERS,
    PROPENSITY_SCORE_WEIGHT_FIELD,
    STARTS,
    _atomic_json,
    _atomic_pickle,
    estimate_reference_aipw,
    prepare_matching_split,
    prepared_signature,
    read_weights,
    split_matching_group,
    split_reference_and_five_matching_groups,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--weights-json", type=Path, default=DEFAULT_WEIGHTS)
    parser.add_argument("--seed", type=int, default=919)
    parser.add_argument("--multipliers", type=float, nargs="+", default=list(MULTIPLIERS))
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    if not args.input.is_file():
        parser.error(f"Cohort CSV not found: {args.input}")
    if not args.weights_json.is_file():
        parser.error(f"PS-augmented LLM weights not found: {args.weights_json}")
    if not args.multipliers or len(set(args.multipliers)) != len(args.multipliers):
        parser.error("--multipliers must be nonempty and unique")
    if any(value <= 0 for value in args.multipliers):
        parser.error("--multipliers must be positive")

    weights = read_weights(args.weights_json)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=False)

    print(
        "Creating five disjoint matching groups (~1% each); the remaining ~95% "
        "will be the AIPW reference.",
        flush=True,
    )
    reference_source, reference_counts, matching_groups = split_reference_and_five_matching_groups(
        args.input, args.seed
    )
    print(
        f"Reference rows={reference_counts['rows']:,}; matching rows="
        f"{reference_counts['matching_pool_rows']:,}; groups="
        f"{reference_counts['matching_group_rows']}",
        flush=True,
    )

    print("Estimating the AIPW reference on the disjoint ~95% reference partition.", flush=True)
    reference_att, reference_estimates = estimate_reference_aipw(reference_source, reference_counts)
    _atomic_json(output_dir / "aipw_reference.json", reference_estimates)

    split_counts = []
    for fold_index, sample in enumerate(matching_groups):
        fold_name = f"fold_{fold_index + 1}"
        fold_dir = output_dir / fold_name
        fold_dir.mkdir()
        split_seed = args.seed + fold_index + 1
        splits = split_matching_group(sample, split_seed)
        counts = {"split_seed": split_seed}
        for name in ("train", "validation"):
            print(
                f"Preparing {fold_name} {name}: {len(splits[name]):,} rows.",
                flush=True,
            )
            prepared = prepare_matching_split(f"{fold_name}_{name}", splits[name], use_ps=True)
            _atomic_pickle(fold_dir / f"{name}.pkl", prepared)
            counts[name] = {
                "rows": int(len(splits[name])),
                "treated": int(splits[name]["treatment_binary"].sum()),
            }
        _atomic_pickle(fold_dir / "test.pkl", splits["test"])
        counts["test"] = {
            "rows": int(len(splits["test"])),
            "treated": int(splits["test"]["treatment_binary"].sum()),
        }
        split_counts.append(counts)
        matching_groups[fold_index] = sample.iloc[0:0].copy()
        del sample, splits

    _atomic_pickle(output_dir / "llm_weights.pkl", weights)
    grid_fields = [*FIELD_ORDER, PROPENSITY_SCORE_WEIGHT_FIELD]
    combinations = len(args.multipliers) ** len(grid_fields)
    manifest = {
        "format_version": 2,
        "status": "prepared",
        "input": str(args.input.resolve()),
        "input_size_bytes": args.input.stat().st_size,
        "weights_json": str(args.weights_json.resolve()),
        "reference_fraction_target": 0.95,
        "matching_fraction_target": 0.05,
        "matching_groups_n": MATCHING_FOLDS,
        "reference_counts": reference_counts,
        "reference_aipw_att_g": reference_att,
        "matching_split_fractions": {"train": 0.6, "validation": 0.2, "test": 0.2},
        "matching_split_counts_by_fold": split_counts,
        "seed": int(args.seed),
        "starting_weights": weights,
        "grid_fields": grid_fields,
        "multipliers": [float(value) for value in args.multipliers],
        "starts": list(STARTS),
        "combinations_per_start": combinations,
        "total_weight_vectors": len(STARTS) * combinations,
        "validation_aggregation": "mean absolute ATT gap from the shared AIPW reference across five validation folds",
        "reference_is_disjoint_from_all_matching_groups": True,
        "test_used_during_search": False,
    }
    manifest["prepared_signature"] = prepared_signature(manifest)
    manifest["prepared_at_utc"] = datetime.now(timezone.utc).isoformat()
    manifest["prepared_dir"] = str(output_dir)
    _atomic_json(output_dir / "manifest.json", manifest)
    print(f"AIPW reference ATT: {reference_att:.4f} g.", flush=True)
    print(
        f"Prepared {MATCHING_FOLDS} matching folds; {len(grid_fields)} grid dimensions; "
        f"{combinations:,} combinations/start; {manifest['total_weight_vectors']:,} "
        "weight vectors total.",
        flush=True,
    )
    print(f"Output: {output_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
