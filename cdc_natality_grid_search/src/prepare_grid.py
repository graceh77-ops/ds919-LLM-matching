"""Build the disjoint 80% AIPW reference and matching-pool grid pilot."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from grid_common import (
    DEFAULT_INPUT,
    DEFAULT_WEIGHTS,
    FIELD_ORDER,
    MULTIPLIERS,
    PROPENSITY_SCORE_WEIGHT_FIELD,
    STARTS,
    _atomic_json,
    _atomic_pickle,
    estimate_reference_aipw,
    prepare_matching_split,
    prepared_signature,
    read_weights,
    split_matching_pilot,
    split_reference_and_sample_matching_pool,
)


PROJECT_DIR = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--weights-json", type=Path, default=DEFAULT_WEIGHTS)
    parser.add_argument("--matching-fraction", type=float, default=0.20)
    parser.add_argument("--pilot-rows", type=int, default=30_000)
    parser.add_argument("--seed", type=int, default=919)
    parser.add_argument("--multipliers", type=float, nargs="+", default=list(MULTIPLIERS))
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    if not args.input.is_file():
        parser.error(f"Cohort CSV not found: {args.input}")
    if not args.weights_json.is_file():
        parser.error(f"PS-augmented LLM weights not found: {args.weights_json}")
    if args.pilot_rows < 100:
        parser.error("--pilot-rows must be at least 100")
    if not args.multipliers or len(set(args.multipliers)) != len(args.multipliers):
        parser.error("--multipliers must be nonempty and unique")
    if any(value <= 0 for value in args.multipliers):
        parser.error("--multipliers must be positive")

    weights = read_weights(args.weights_json)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=False)

    print(
        f"Partitioning cohort: reference={1 - args.matching_fraction:.0%}; "
        f"matching pool={args.matching_fraction:.0%}.",
        flush=True,
    )
    reference_source, reference_counts, matching_sample = split_reference_and_sample_matching_pool(
        args.input, args.matching_fraction, args.pilot_rows, args.seed
    )
    print(
        f"Reference rows={reference_counts['rows']:,}; sampled matching rows="
        f"{len(matching_sample):,} of {reference_counts['matching_pool_rows']:,}.",
        flush=True,
    )

    print("Fitting AIPW reference using only the reference partition.", flush=True)
    reference_att, reference_estimates = estimate_reference_aipw(reference_source, reference_counts)
    _atomic_json(output_dir / "aipw_reference.json", reference_estimates)

    splits = split_matching_pilot(matching_sample, args.seed)
    split_counts = {}
    for name in ("train", "validation"):
        print(f"Preparing {name} matching sample ({len(splits[name]):,} rows).", flush=True)
        prepared = prepare_matching_split(name, splits[name], use_ps=True)
        _atomic_pickle(output_dir / f"{name}.pkl", prepared)
        split_counts[name] = {
            "rows": int(len(splits[name])),
            "treated": int(splits[name]["treatment_binary"].sum()),
        }

    # Save raw test rows; the merger prepares and evaluates them only after
    # every shard has completed and both validation winners are fixed.
    _atomic_pickle(output_dir / "test_sample.pkl", splits["test"])
    split_counts["test"] = {
        "rows": int(len(splits["test"])),
        "treated": int(splits["test"]["treatment_binary"].sum()),
    }
    _atomic_pickle(output_dir / "llm_weights.pkl", weights)

    grid_fields = [*FIELD_ORDER, PROPENSITY_SCORE_WEIGHT_FIELD]
    combinations = len(args.multipliers) ** len(grid_fields)
    manifest = {
        "format_version": 1,
        "status": "prepared",
        "input": str(args.input.resolve()),
        "input_size_bytes": args.input.stat().st_size,
        "weights_json": str(args.weights_json.resolve()),
        "matching_fraction": float(args.matching_fraction),
        "reference_fraction": float(1 - args.matching_fraction),
        "reference_counts": reference_counts,
        "reference_aipw_att_g": reference_att,
        "pilot_rows_from_matching_pool": int(args.pilot_rows),
        "matching_split_fractions": {"train": 0.6, "validation": 0.2, "test": 0.2},
        "matching_split_counts": split_counts,
        "seed": int(args.seed),
        "starting_weights": weights,
        "grid_fields": grid_fields,
        "multipliers": [float(value) for value in args.multipliers],
        "starts": list(STARTS),
        "combinations_per_start": combinations,
        "total_weight_vectors": len(STARTS) * combinations,
        "reference_is_disjoint_from_matching_pool": True,
        "test_used_during_search": False,
    }
    manifest["prepared_signature"] = prepared_signature(manifest)
    manifest["prepared_at_utc"] = datetime.now(timezone.utc).isoformat()
    manifest["prepared_dir"] = str(output_dir)
    _atomic_json(output_dir / "manifest.json", manifest)
    print(f"Reference AIPW ATT: {reference_att:.4f} g.", flush=True)
    print(
        f"Prepared pilot: {len(grid_fields)} dimensions, {combinations:,} combinations/start, "
        f"{manifest['total_weight_vectors']:,} weight vectors total.",
        flush=True,
    )
    print(f"Output: {output_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
