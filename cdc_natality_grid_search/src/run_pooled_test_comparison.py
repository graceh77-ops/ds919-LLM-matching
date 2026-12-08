"""Compare fixed baselines and selected grid weights on the pooled held-out 1% test sample."""

from __future__ import annotations

import argparse
import json
import pickle
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd

from grid_common import MATCHING_FOLDS, _atomic_json
from run_baseline_comparison import (
    evaluate_method,
    prepare_split,
    read_weight_sets,
    write_rows,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    selection_source = parser.add_mutually_exclusive_group(required=True)
    selection_source.add_argument("--grid-results", type=Path)
    selection_source.add_argument("--interim-shards-dir", type=Path)
    parser.add_argument("--prefix-dimensions", type=int)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--llm-weights",
        action="append",
        default=[],
        metavar="LABEL=JSON_PATH",
        help="Named 12-score fixed LLM weight file; repeat once per prompt variant.",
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

    selected: dict[str, dict[str, Any]] = {}
    selection_source_text: str
    checkpoints_scanned = 0
    if args.grid_results is not None:
        grid_path = args.grid_results.resolve()
        if not grid_path.is_file():
            parser.error(f"Merged grid results not found: {grid_path}")
        grid_results = json.loads(grid_path.read_text(encoding="utf-8"))
        if grid_results.get("prepared_signature") != manifest.get("prepared_signature"):
            parser.error("Merged grid results do not belong to the supplied prepared data")
        if grid_results.get("status") != "complete":
            parser.error("Merged grid results are not complete")
        selected = grid_results.get("best_by_start", {})
        selection_source_text = str(grid_path)
        if not all(start in selected and "weights" in selected[start] for start in ("identity", "llm")):
            parser.error("Merged grid results do not contain both selected weight vectors")
    else:
        if args.prefix_dimensions is None or args.prefix_dimensions < 1:
            parser.error("--prefix-dimensions is required with --interim-shards-dir")
        shards_dir = args.interim_shards_dir.resolve()
        if not shards_dir.is_dir():
            parser.error(f"Interim shard directory not found: {shards_dir}")
        selected = {"identity": None, "llm": None}  # type: ignore[assignment]
        selected_order = {"identity": None, "llm": None}
        for checkpoint_path in sorted(
            shards_dir.glob(f"prefix{args.prefix_dimensions}_shard*/checkpoint.json")
        ):
            state = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            signature = state.get("signature", {})
            if signature.get("prepared_signature") != manifest.get("prepared_signature"):
                parser.error(f"Checkpoint uses another prepared dataset: {checkpoint_path}")
            if signature.get("prefix_dimensions") != args.prefix_dimensions:
                parser.error(f"Checkpoint uses a different shard layout: {checkpoint_path}")
            if signature.get("starts") != ["identity", "llm"]:
                parser.error(f"Checkpoint does not contain both search starts: {checkpoint_path}")
            checkpoints_scanned += 1
            for start in ("identity", "llm"):
                row = state.get("best_by_start", {}).get(start)
                if not row or "weights" not in row:
                    continue
                order = (
                    float(row["validation_gap_g"]),
                    float(row["training_gap_g"]),
                    int(row["candidate_index"]),
                )
                if selected_order[start] is None or order < selected_order[start]:
                    selected[start] = {**row, "checkpoint": str(checkpoint_path)}
                    selected_order[start] = order
        if not all(selected[start] for start in ("identity", "llm")):
            parser.error(
                "No checkpointed best-so-far vector found for both starts; "
                "wait until each start has at least one saved candidate."
            )
        selection_source_text = str(shards_dir)

    try:
        weight_sets = read_weight_sets(args.llm_weights, manifest["starting_weights"])
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        parser.error(str(exc))

    grid_weights = {
        "grid_identity_selected": selected["identity"]["weights"],
        "grid_llm_selected": selected["llm"]["weights"],
    }
    all_weights = {**weight_sets, **grid_weights}
    if set(weight_sets) & set(grid_weights):
        parser.error("A fixed LLM weight label conflicts with a grid-selected label")

    test_frames = []
    observed_counts = []
    for fold in range(1, MATCHING_FOLDS + 1):
        fold_dir = root / f"fold_{fold}"
        with (fold_dir / "test.pkl").open("rb") as stream:
            frame = pickle.load(stream)
        expected = manifest["matching_split_counts_by_fold"][fold - 1]["test"]
        observed = {
            "rows": int(len(frame)),
            "treated": int(frame["treatment_binary"].sum()),
        }
        if observed != expected:
            raise RuntimeError(f"Fold {fold} test-count mismatch: {observed} != {expected}")
        observed_counts.append({"fold": fold, **observed})
        test_frames.append(frame)
        print(f"Loaded held-out test portion {fold}/{MATCHING_FOLDS}: {len(frame):,} rows.", flush=True)

    pooled_test = pd.concat(test_frames, ignore_index=True)
    del test_frames
    expected_rows = sum(item["test"]["rows"] for item in manifest["matching_split_counts_by_fold"])
    expected_treated = sum(item["test"]["treated"] for item in manifest["matching_split_counts_by_fold"])
    observed_treated = int(pooled_test["treatment_binary"].sum())
    if len(pooled_test) != expected_rows or observed_treated != expected_treated:
        raise RuntimeError(
            f"Pooled test count mismatch: rows {len(pooled_test):,}/{expected_rows:,}; "
            f"treated {observed_treated:,}/{expected_treated:,}."
        )

    prepared = prepare_split(pooled_test, all_weights)
    reference_att = float(manifest["reference_aipw_att_g"])
    fixed_methods = [
        "identity_covariates_only",
        "pca_covariates_only",
        "propensity_score_logit",
        "identity_ps_augmented",
        "pca_ps_augmented",
    ]
    for label in weight_sets:
        fixed_methods.extend([
            f"llm_{label}_covariates_only",
            f"llm_{label}_column_normalized_sensitivity",
            f"llm_{label}_ps_augmented",
        ])
    methods = [
        *fixed_methods,
        "llm_grid_identity_selected_ps_augmented",
        "llm_grid_llm_selected_ps_augmented",
    ]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(
            lambda method: evaluate_method(prepared, method, reference_att, 0, "pooled_test_1pct"),
            methods,
        ))

    output.mkdir(parents=True)
    write_rows(output / "pooled_test_1pct_results.csv", rows)
    summary = sorted(rows, key=lambda row: float(row["absolute_error_g"]))
    write_rows(output / "pooled_test_1pct_summary.csv", summary)
    _atomic_json(output / "pooled_test_1pct_metadata.json", {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "prepared_dir": str(root),
        "grid_selection_source": selection_source_text,
        "grid_selection_mode": "interim_best_so_far" if args.interim_shards_dir is not None else "completed_grid",
        "interim_checkpoints_scanned": checkpoints_scanned,
        "reference_aipw_att_g": reference_att,
        "pooled_test_rows": int(len(pooled_test)),
        "pooled_test_treated": observed_treated,
        "pooled_test_controls": int(len(pooled_test) - observed_treated),
        "test_portion_counts_by_fold": observed_counts,
        "matching_design": "Concatenate the five disjoint 0.2% test portions, then match once across the pooled ~1% test sample.",
        "grid_weights": {
            "identity": {
                "candidate_index": selected["identity"].get("candidate_index"),
                "validation_gap_g": selected["identity"].get("validation_gap_g"),
                "weights": selected["identity"]["weights"],
                "checkpoint": selected["identity"].get("checkpoint"),
            },
            "llm": {
                "candidate_index": selected["llm"].get("candidate_index"),
                "validation_gap_g": selected["llm"].get("validation_gap_g"),
                "weights": selected["llm"]["weights"],
                "checkpoint": selected["llm"].get("checkpoint"),
            },
        },
        "fixed_llm_weight_sets": weight_sets,
        "grid_search_test_data_used_for_selection": False,
        "interpretation_note": (
            "One pooled test-sample ATT per method; report absolute gaps, not an RMSE across folds. "
            "Interim checkpoint results are exploratory and must not be used to alter search decisions."
        ),
    })

    print(f"Pooled test rows: {len(pooled_test):,}; treated: {observed_treated:,}.", flush=True)
    print(f"Grid selection source: {selection_source_text}", flush=True)
    if args.interim_shards_dir is not None:
        print(f"Best-so-far checkpoints scanned: {checkpoints_scanned}.", flush=True)
        for start in ("identity", "llm"):
            print(
                f"Interim {start} candidate {selected[start]['candidate_index']}: "
                f"validation mean absolute gap={selected[start]['validation_gap_g']:.3f} g.",
                flush=True,
            )
    print(f"AIPW reference: {reference_att:.3f} g", flush=True)
    print("METHOD | MATCHED ATT (g) | ABS GAP VS AIPW (g) | MAX SMD", flush=True)
    for row in summary:
        print(
            f"{row['method']} | {float(row['matched_att_g']):.3f} | "
            f"{float(row['absolute_error_g']):.3f} | {float(row['max_abs_smd_after']):.3f}",
            flush=True,
        )
    print(f"Pooled test comparison outputs: {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
