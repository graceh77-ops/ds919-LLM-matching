"""Prepare, score, and summarize fixed matching methods on disjoint groups."""

from __future__ import annotations

import argparse
import csv
import json
import math
import pickle
import re
from pathlib import Path
from statistics import mean, stdev
from typing import Any

import numpy as np
import pandas as pd

from grid_common import MATCHING_FOLDS, _atomic_json
from run_baseline_comparison import (
    evaluate_method,
    prepare_split,
    read_weight_sets,
    write_rows,
)

DEFAULT_GROUPS_N = 25


def _method_names(weight_sets: dict[str, Any]) -> list[str]:
    methods = [
        "identity_covariates_only",
        "pca_covariates_only",
        "propensity_score_logit",
        "identity_ps_augmented",
        "pca_ps_augmented",
    ]
    for label in weight_sets:
        safe_label = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower()
        methods.extend([
            f"llm_{safe_label}_covariates_only",
            f"llm_{safe_label}_column_normalized_sensitivity",
            f"llm_{safe_label}_ps_augmented",
        ])
    return methods


def _load_matching_pool(source_root: Path, source_manifest: dict[str, Any]) -> pd.DataFrame:
    frames = []
    for group_index in range(1, MATCHING_FOLDS + 1):
        group_dir = source_root / f"fold_{group_index}"
        for split_name in ("train", "validation"):
            with (group_dir / f"{split_name}.pkl").open("rb") as stream:
                cached = pickle.load(stream)
            frames.append(cached["frame"])
            del cached
        with (group_dir / "test.pkl").open("rb") as stream:
            frames.append(pickle.load(stream))

    matching_pool = pd.concat(frames, ignore_index=True)
    del frames
    expected_rows = int(source_manifest["reference_counts"]["matching_pool_rows"])
    expected_treated = int(sum(source_manifest["reference_counts"]["matching_group_treated"]))
    observed_treated = int(matching_pool["treatment_binary"].sum())
    if len(matching_pool) != expected_rows or observed_treated != expected_treated:
        raise RuntimeError(
            "Reconstructed matching-pool count mismatch: "
            f"rows {len(matching_pool):,}/{expected_rows:,}; "
            f"treated {observed_treated:,}/{expected_treated:,}."
        )
    if matching_pool["record_number"].duplicated().any():
        raise RuntimeError("Reconstructed matching pool contains duplicate record numbers.")
    return matching_pool


def prepare(args: argparse.Namespace) -> int:
    source_root = args.source_prepared_dir.resolve()
    output = args.output_dir.resolve()
    manifest_path = source_root / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Source manifest not found: {manifest_path}")
    if output.exists():
        raise FileExistsError(f"Output directory already exists: {output}")

    source_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        source_manifest.get("format_version") != 2
        or source_manifest.get("matching_groups_n") != MATCHING_FOLDS
    ):
        raise ValueError("Source must be the prepared five-group 95/5 grid-search directory.")
    weight_sets = read_weight_sets(
        args.llm_weights, source_manifest["starting_weights"]
    )
    methods = _method_names(weight_sets)

    print("Reassembling the five source folds into the existing 5% matching pool.", flush=True)
    matching_pool = _load_matching_pool(source_root, source_manifest)
    row_count = len(matching_pool)

    # Randomize rows within treatment-by-year strata, then distribute each
    # stratum round-robin so every group has a similar treatment/year mix.
    rng = np.random.default_rng(args.seed)
    groups_n = int(args.groups)
    if groups_n < 2:
        raise ValueError("--groups must be at least 2.")
    assignment = np.full(row_count, -1, dtype=np.int16)
    for positions in matching_pool.groupby(
        ["treatment_binary", "birth_year"], sort=True, observed=True
    ).indices.values():
        shuffled = rng.permutation(np.asarray(positions, dtype=np.int64))
        offset = int(rng.integers(groups_n))
        assignment[shuffled] = (np.arange(len(shuffled), dtype=np.int64) + offset) % groups_n
    if (assignment < 0).any():
        raise RuntimeError("Some matching-pool rows were not assigned to a group.")

    output.mkdir(parents=True)
    groups_dir = output / "groups"
    groups_dir.mkdir()
    group_counts = []
    for group_index in range(groups_n):
        frame = matching_pool.iloc[np.flatnonzero(assignment == group_index)].reset_index(drop=True)
        treated = int(frame["treatment_binary"].sum())
        if treated == 0 or treated == len(frame):
            raise RuntimeError(f"Group {group_index + 1} lacks one treatment arm.")
        group_path = groups_dir / f"group_{group_index + 1:02d}.pkl"
        with group_path.open("wb") as stream:
            pickle.dump(frame, stream, protocol=pickle.HIGHEST_PROTOCOL)
        group_counts.append({
            "group": group_index + 1,
            "rows": int(len(frame)),
            "treated": treated,
            "controls": int(len(frame) - treated),
        })
        print(
            f"Saved group {group_index + 1}/{groups_n}: "
            f"{len(frame):,} rows, {treated:,} treated.",
            flush=True,
        )

    with (output / "fixed_weight_sets.json").open("w", encoding="utf-8") as stream:
        json.dump(weight_sets, stream, indent=2)
        stream.write("\n")
    _atomic_json(output / "manifest.json", {
        "status": "prepared",
        "source_prepared_dir": str(source_root),
        "source_prepared_signature": source_manifest["prepared_signature"],
        "source_reference_aipw_att_g": float(source_manifest["reference_aipw_att_g"]),
        "source_reference_rows": int(source_manifest["reference_counts"]["rows"]),
        "matching_pool_rows": int(row_count),
        "matching_pool_treated": int(matching_pool["treatment_binary"].sum()),
        "matching_pool_controls": int(row_count - matching_pool["treatment_binary"].sum()),
        "groups_n": groups_n,
        "target_group_fraction_of_full_cohort": (
            row_count / (row_count + int(source_manifest["reference_counts"]["rows"])) / groups_n
        ),
        "seed": int(args.seed),
        "grouping": (
            f"{groups_n} disjoint groups, stratified by treatment_binary and birth_year; "
            "rows shuffled and assigned round-robin within strata."
        ),
        "group_counts": group_counts,
        "fixed_methods": methods,
        "llm_weight_sets": weight_sets,
        "aipw_reference_reestimated": False,
        "aipw_reference_note": "The reference is the unchanged estimate from the disjoint 95% source partition; it is an estimated benchmark, not known causal truth.",
    })
    print(
        f"Prepared {groups_n} disjoint groups from {row_count:,} rows; "
        f"reference AIPW remains {source_manifest['reference_aipw_att_g']:.3f} g.",
        flush=True,
    )
    print(f"Prepared directory: {output}", flush=True)
    return 0


def score(args: argparse.Namespace) -> int:
    root = args.prepared_dir.resolve()
    output = args.output_dir.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    groups_n = int(manifest.get("groups_n", 0))
    if manifest.get("status") != "prepared" or groups_n < 2:
        raise ValueError("Prepared directory does not contain a valid grouped run.")
    if not 1 <= args.group_index <= groups_n:
        raise ValueError(f"--group-index must be between 1 and {groups_n}.")
    with (root / "fixed_weight_sets.json").open("r", encoding="utf-8") as stream:
        weight_sets = json.load(stream)
    group_path = root / "groups" / f"group_{args.group_index:02d}.pkl"
    with group_path.open("rb") as stream:
        frame = pickle.load(stream)
    expected = manifest["group_counts"][args.group_index - 1]
    if len(frame) != int(expected["rows"]) or int(frame["treatment_binary"].sum()) != int(expected["treated"]):
        raise RuntimeError(f"Group {args.group_index} count check failed.")

    prepared = prepare_split(frame, weight_sets)
    methods = list(manifest["fixed_methods"])
    reference_att = float(manifest["source_reference_aipw_att_g"])
    group_fraction = float(manifest["target_group_fraction_of_full_cohort"])
    group_pct = group_fraction * 100
    rows = [
        evaluate_method(
            prepared,
            method,
            reference_att,
            args.group_index,
            f"fixed_{group_pct:.4g}pct_group",
        )
        for method in methods
    ]
    output.mkdir(parents=True, exist_ok=True)
    result_path = output / f"group_{args.group_index:02d}.csv"
    temporary = result_path.with_suffix(".csv.tmp")
    write_rows(temporary, rows)
    temporary.replace(result_path)
    print(
        f"Scored group {args.group_index}/{groups_n}: {len(frame):,} rows, "
        f"{int(frame['treatment_binary'].sum()):,} treated; {len(methods)} fixed methods.",
        flush=True,
    )
    print(f"Output: {result_path}", flush=True)
    return 0


def merge(args: argparse.Namespace) -> int:
    root = args.prepared_dir.resolve()
    result_dir = args.results_dir.resolve()
    output = args.output_dir.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    groups_n = int(manifest.get("groups_n", 0))
    if manifest.get("status") != "prepared" or groups_n < 2:
        raise ValueError("Prepared directory does not contain a valid grouped run.")
    if output.exists():
        raise FileExistsError(f"Summary output directory already exists: {output}")

    methods = list(manifest["fixed_methods"])
    rows: list[dict[str, Any]] = []
    missing = []
    for group_index in range(1, groups_n + 1):
        path = result_dir / f"group_{group_index:02d}.csv"
        if not path.is_file():
            missing.append(group_index)
            continue
        with path.open(newline="", encoding="utf-8") as stream:
            group_rows = list(csv.DictReader(stream))
        if {row["method"] for row in group_rows} != set(methods) or len(group_rows) != len(methods):
            raise RuntimeError(f"Unexpected method rows in {path}.")
        rows.extend(group_rows)
    if missing:
        raise RuntimeError(f"Missing group result files for groups: {missing}")

    summaries = []
    for method in methods:
        method_rows = [row for row in rows if row["method"] == method]
        if len(method_rows) != groups_n:
            raise RuntimeError(f"Method {method} has {len(method_rows)} rows, expected {groups_n}.")
        errors = [float(row["error_vs_reference_aipw_g"]) for row in method_rows]
        abs_errors = [abs(error) for error in errors]
        treated_total = sum(int(row["treated_n"]) for row in method_rows)
        pooled_att = sum(
            float(row["matched_att_g"]) * int(row["treated_n"]) for row in method_rows
        ) / treated_total
        summaries.append({
            "method": method,
            "groups_n": groups_n,
            "mean_matched_att_g": mean(float(row["matched_att_g"]) for row in method_rows),
            "treated_weighted_pooled_matched_att_g": pooled_att,
            "reference_aipw_att_g": float(manifest["source_reference_aipw_att_g"]),
            "absolute_gap_of_treated_weighted_pooled_att_g": abs(
                pooled_att - float(manifest["source_reference_aipw_att_g"])
            ),
            "rmse_across_group_errors_g": math.sqrt(mean(error * error for error in errors)),
            "mean_absolute_group_error_g": mean(abs_errors),
            "sd_absolute_group_error_g": stdev(abs_errors) if len(abs_errors) > 1 else 0.0,
            "mean_max_abs_smd_after": mean(float(row["max_abs_smd_after"]) for row in method_rows),
        })

    output.mkdir(parents=True)
    write_rows(output / "results_by_group.csv", rows)
    write_rows(output / "summary.csv", summaries)
    _atomic_json(output / "run_metadata.json", {
        "status": "complete",
        "prepared_dir": str(root),
        "source_prepared_signature": manifest["source_prepared_signature"],
        "results_dir": str(result_dir),
        "reference_aipw_att_g": float(manifest["source_reference_aipw_att_g"]),
        "groups_n": groups_n,
        "group_rows": manifest["group_counts"],
        "fixed_methods": methods,
        "matching_design": (
            f"{groups_n} disjoint groups from the existing matching pool; "
            "each method matches only within its group."
        ),
        "rmse_definition": "Square root of the mean squared group-level matched ATT errors versus the shared 95% AIPW reference.",
        "independence_note": "The groups are disjoint partitions of one fixed 5% sample and share one AIPW reference; they are not 25 independent draws from the full population.",
    })
    print(f"AIPW reference: {manifest['source_reference_aipw_att_g']:.3f} g", flush=True)
    print(f"METHOD | {groups_n}-GROUP RMSE (g) | MEAN ABS GAP (g) | MEAN MAX SMD", flush=True)
    for row in sorted(summaries, key=lambda item: item["rmse_across_group_errors_g"]):
        print(
            f"{row['method']} | {row['rmse_across_group_errors_g']:.3f} | "
            f"{row['mean_absolute_group_error_g']:.3f} | {row['mean_max_abs_smd_after']:.3f}",
            flush=True,
        )
    print(f"Summary directory: {output}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser("prepare", help="repartition the matching pool")
    prepare_parser.add_argument("--source-prepared-dir", type=Path, required=True)
    prepare_parser.add_argument("--output-dir", type=Path, required=True)
    prepare_parser.add_argument("--groups", type=int, default=DEFAULT_GROUPS_N)
    prepare_parser.add_argument("--seed", type=int, default=20261206)
    prepare_parser.add_argument("--llm-weights", action="append", default=[], metavar="LABEL=JSON_PATH")
    prepare_parser.set_defaults(func=prepare)

    score_parser = subparsers.add_parser("score", help="score one array group")
    score_parser.add_argument("--prepared-dir", type=Path, required=True)
    score_parser.add_argument("--group-index", type=int, required=True)
    score_parser.add_argument("--output-dir", type=Path, required=True)
    score_parser.set_defaults(func=score)

    merge_parser = subparsers.add_parser("merge", help="summarize all scored groups")
    merge_parser.add_argument("--prepared-dir", type=Path, required=True)
    merge_parser.add_argument("--results-dir", type=Path, required=True)
    merge_parser.add_argument("--output-dir", type=Path, required=True)
    merge_parser.set_defaults(func=merge)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
