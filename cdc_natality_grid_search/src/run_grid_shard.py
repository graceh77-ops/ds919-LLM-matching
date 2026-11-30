"""Score one disjoint, resumable grid shard across five validation folds."""

from __future__ import annotations

import json
import pickle
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean
from typing import Any

from grid_common import MATCHING_FOLDS, STARTS, _atomic_json, candidate_weights, gap_to_reference


def unrank_product(index: int, radix: int, length: int) -> list[int]:
    if index < 0 or index >= radix**length:
        raise ValueError("Product index is out of range.")
    digits = [0] * length
    for pos in range(length - 1, -1, -1):
        digits[pos] = index % radix
        index //= radix
    return digits


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--prefix-dimensions", type=int, required=True)
    parser.add_argument("--shard-index", type=int, required=True)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=0)
    parser.add_argument("--checkpoint-every", type=int, default=10)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    root = args.prepared_dir.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format_version") != 2 or manifest.get("matching_groups_n") != MATCHING_FOLDS:
        parser.error("Prepared data is not the five-fold 95/5 experiment format")
    fields = list(manifest["grid_fields"])
    multipliers = [float(value) for value in manifest["multipliers"]]
    radix = len(multipliers)
    dimensions = len(fields)
    if not 1 <= args.prefix_dimensions <= dimensions:
        parser.error("--prefix-dimensions must be within the grid dimension count")
    if args.workers < 1 or args.checkpoint_every < 1 or args.batch_size < 0:
        parser.error("workers/checkpoint-every must be positive and batch-size nonnegative")

    shard_count = radix**args.prefix_dimensions
    if not 0 <= args.shard_index < shard_count:
        parser.error(f"--shard-index must be 0 through {shard_count - 1}")
    suffix_dimensions = dimensions - args.prefix_dimensions
    combinations_per_shard = radix**suffix_dimensions
    prefix_digits = unrank_product(args.shard_index, radix, args.prefix_dimensions)
    prefix_values = [multipliers[digit] for digit in prefix_digits]
    shard_dir = root / "shards" / f"prefix{args.prefix_dimensions}_shard{args.shard_index:08d}"
    checkpoint = shard_dir / "checkpoint.json"
    signature = {
        "prepared_signature": manifest["prepared_signature"],
        "prefix_dimensions": args.prefix_dimensions,
        "shard_index": args.shard_index,
        "combination_count": combinations_per_shard,
        "starts": list(STARTS),
    }

    if args.resume:
        if not checkpoint.is_file():
            parser.error(f"Checkpoint not found: {checkpoint}")
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
        if state.get("signature") != signature:
            parser.error("Checkpoint does not match this shard configuration")
        if state.get("status") == "completed":
            print(f"Already completed: {shard_dir}", flush=True)
            return 0
    else:
        shard_dir.mkdir(parents=True, exist_ok=False)
        state = {
            "status": "running",
            "signature": signature,
            "next_suffix_index": 0,
            "best_by_start": {start: None for start in STARTS},
            "training_seconds_sum_by_start": {start: 0.0 for start in STARTS},
            "validation_seconds_sum_by_start": {start: 0.0 for start in STARTS},
        }
        _atomic_json(checkpoint, state)

    train_folds = []
    validation_folds = []
    for fold_index in range(MATCHING_FOLDS):
        fold_dir = root / f"fold_{fold_index + 1}"
        with (fold_dir / "train.pkl").open("rb") as stream:
            train_folds.append(pickle.load(stream))
        with (fold_dir / "validation.pkl").open("rb") as stream:
            validation_folds.append(pickle.load(stream))
    reference_att = float(manifest["reference_aipw_att_g"])

    batch_size = args.batch_size or max(8, args.workers * 8)
    suffix_start = int(state["next_suffix_index"])
    elapsed_before = float(state.get("elapsed_seconds_total", 0.0))
    started = time.perf_counter()
    batches_done = 0
    print(
        f"Shard {args.shard_index + 1}/{shard_count}: {combinations_per_shard:,} "
        f"combinations ({2 * combinations_per_shard:,} weight vectors), "
        f"scored on {MATCHING_FOLDS} train/validation folds; starting at {suffix_start:,}.",
        flush=True,
    )

    def timed_mean_gap(folds, weights):
        tick = time.perf_counter()
        gaps = [gap_to_reference(fold, weights, reference_att) for fold in folds]
        return mean(gaps), gaps, time.perf_counter() - tick

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while suffix_start < combinations_per_shard:
            suffix_end = min(suffix_start + batch_size, combinations_per_shard)
            candidate_multipliers = []
            candidate_indices = []
            for suffix_index in range(suffix_start, suffix_end):
                suffix_digits = unrank_product(suffix_index, radix, suffix_dimensions) if suffix_dimensions else []
                digits = [*prefix_digits, *suffix_digits]
                candidate_multipliers.append({
                    field: multipliers[digit] for field, digit in zip(fields, digits)
                })
                candidate_indices.append(args.shard_index * combinations_per_shard + suffix_index)

            for start in STARTS:
                base = (
                    {field: 1.0 for field in manifest["starting_weights"]}
                    if start == "identity"
                    else manifest["starting_weights"]
                )
                candidates = [candidate_weights(base, fields, values) for values in candidate_multipliers]
                train_results = list(pool.map(lambda w: timed_mean_gap(train_folds, w), candidates))
                validation_results = list(pool.map(lambda w: timed_mean_gap(validation_folds, w), candidates))
                for i, weights in enumerate(candidates):
                    train_gap, train_fold_gaps, train_seconds = train_results[i]
                    validation_gap, validation_fold_gaps, validation_seconds = validation_results[i]
                    row = {
                        "start": start,
                        "candidate_index": candidate_indices[i],
                        "multipliers": candidate_multipliers[i],
                        "weights": weights,
                        "training_gap_g": float(train_gap),
                        "validation_gap_g": float(validation_gap),
                        "training_fold_gaps_g": [float(value) for value in train_fold_gaps],
                        "validation_fold_gaps_g": [float(value) for value in validation_fold_gaps],
                        "training_evaluation_seconds": float(train_seconds),
                        "validation_evaluation_seconds": float(validation_seconds),
                    }
                    best = state["best_by_start"][start]
                    order = (row["validation_gap_g"], row["training_gap_g"], row["candidate_index"])
                    if best is None or order < (
                        best["validation_gap_g"], best["training_gap_g"], best["candidate_index"]
                    ):
                        state["best_by_start"][start] = row
                    state["training_seconds_sum_by_start"][start] += train_seconds
                    state["validation_seconds_sum_by_start"][start] += validation_seconds

            state["next_suffix_index"] = suffix_end
            batches_done += 1
            if batches_done % args.checkpoint_every == 0 or suffix_end == combinations_per_shard:
                state["elapsed_seconds_total"] = elapsed_before + time.perf_counter() - started
                _atomic_json(checkpoint, state)
                print(
                    f"Shard {args.shard_index}: {suffix_end:,}/{combinations_per_shard:,}; "
                    f"mean validation gaps identity={state['best_by_start']['identity']['validation_gap_g']:.3f} g, "
                    f"LLM={state['best_by_start']['llm']['validation_gap_g']:.3f} g.",
                    flush=True,
                )
            suffix_start = suffix_end

    elapsed = time.perf_counter() - started
    completed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    summary = {
        "status": "completed",
        "signature": signature,
        "shard_count": shard_count,
        "combination_count": combinations_per_shard,
        "completed_combination_count": int(state["next_suffix_index"]),
        "weight_vector_evaluations": 2 * combinations_per_shard,
        "weight_vector_fold_evaluations": 2 * combinations_per_shard * MATCHING_FOLDS,
        "prefix_multipliers": dict(zip(fields[:args.prefix_dimensions], prefix_values)),
        "best_by_start": state["best_by_start"],
        "training_seconds_sum_by_start": state["training_seconds_sum_by_start"],
        "validation_seconds_sum_by_start": state["validation_seconds_sum_by_start"],
        "elapsed_seconds_total": elapsed_before + elapsed,
        "completed_at_utc": completed_at,
    }
    _atomic_json(shard_dir / "shard_summary.json", summary)
    state["status"] = "completed"
    state["elapsed_seconds_total"] = elapsed_before + elapsed
    state["completed_at_utc"] = completed_at
    _atomic_json(checkpoint, state)
    print(
        f"Completed shard {args.shard_index}: {combinations_per_shard:,} combinations, "
        f"elapsed {elapsed:.1f}s; {shard_dir}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
