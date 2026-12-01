"""Run fixed CDC matching baselines once on the pooled full 5% matching sample."""

from __future__ import annotations

import argparse
import json
import pickle
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from grid_common import MATCHING_FOLDS, _atomic_json
from run_baseline_comparison import (
    evaluate_method,
    prepare_split,
    read_weight_sets,
    write_rows,
)


def load_group(fold_dir: Path) -> pd.DataFrame:
    pieces = []
    for split in ("train", "validation"):
        with (fold_dir / f"{split}.pkl").open("rb") as stream:
            pieces.append(pickle.load(stream)["frame"])
    with (fold_dir / "test.pkl").open("rb") as stream:
        pieces.append(pickle.load(stream))
    return pd.concat(pieces, ignore_index=True)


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

    frames = []
    observed_groups = []
    expected_counts = manifest["reference_counts"]
    for fold in range(1, MATCHING_FOLDS + 1):
        frame = load_group(root / f"fold_{fold}")
        treated = int(frame["treatment_binary"].sum())
        expected_rows = int(expected_counts["matching_group_rows"][fold - 1])
        expected_treated = int(expected_counts["matching_group_treated"][fold - 1])
        if len(frame) != expected_rows or treated != expected_treated:
            raise RuntimeError(
                f"Group {fold} count mismatch: rows {len(frame):,}/{expected_rows:,}; "
                f"treated {treated:,}/{expected_treated:,}."
            )
        observed_groups.append({
            "fold": fold,
            "rows": int(len(frame)),
            "treated": treated,
            "controls": int(len(frame) - treated),
        })
        frames.append(frame)
        print(f"Loaded group {fold}/{MATCHING_FOLDS}: {len(frame):,} rows.", flush=True)

    pooled = pd.concat(frames, ignore_index=True)
    del frames
    expected_rows = int(expected_counts["matching_pool_rows"])
    expected_treated = int(sum(expected_counts["matching_group_treated"]))
    pooled_treated = int(pooled["treatment_binary"].sum())
    if len(pooled) != expected_rows or pooled_treated != expected_treated:
        raise RuntimeError(
            f"Pooled matching count mismatch: rows {len(pooled):,}/{expected_rows:,}; "
            f"treated {pooled_treated:,}/{expected_treated:,}."
        )

    try:
        weight_sets = read_weight_sets(args.llm_weights, manifest["starting_weights"])
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        parser.error(str(exc))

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

    reference_att = float(manifest["reference_aipw_att_g"])
    print(
        f"Preparing one pooled matching sample: {len(pooled):,} rows, "
        f"{pooled_treated:,} treated; AIPW reference={reference_att:.3f} g.",
        flush=True,
    )
    prepared = prepare_split(pooled, weight_sets)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(
            lambda method: evaluate_method(prepared, method, reference_att, 0, "pooled_5pct"),
            methods,
        ))

    output.mkdir(parents=True)
    write_rows(output / "pooled_5pct_results.csv", rows)
    _atomic_json(output / "pooled_5pct_metadata.json", {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "prepared_dir": str(root),
        "reference_aipw_att_g": reference_att,
        "reference_rows": int(expected_counts["rows"]),
        "matching_rows": int(len(pooled)),
        "matching_treated": pooled_treated,
        "matching_controls": int(len(pooled) - pooled_treated),
        "groups_combined": observed_groups,
        "matching_design": "One match across the pooled five disjoint 1% groups; cross-group matches are allowed.",
        "fixed_methods": methods,
        "llm_weight_sets": weight_sets,
        "grid_search_results_used": False,
        "interpretation_note": "Full-pool fixed-method estimates; not a held-out evaluation of grid-selected weights.",
    })

    print("METHOD | MATCHED ATT (g) | ABS GAP VS AIPW (g) | MAX SMD", flush=True)
    for row in sorted(rows, key=lambda item: float(item["absolute_error_g"])):
        print(
            f"{row['method']} | {row['matched_att_g']:.3f} | "
            f"{row['absolute_error_g']:.3f} | {row['max_abs_smd_after']:.3f}",
            flush=True,
        )
    print(f"Pooled baseline outputs: {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
