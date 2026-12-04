"""Evaluate checkpointed grid winners and fixed baselines on five test folds.

This is an exploratory snapshot evaluator. It reads shard checkpoints without
altering them, selects winners by validation gap only, and writes results to a
separate output directory.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import pickle
from pathlib import Path
from statistics import mean, stdev
from typing import Any

import numpy as np

from grid_common import (
    FIELD_ORDER,
    PROPENSITY_SCORE_WEIGHT_FIELD,
    STARTS,
    _ps_augmented_diagonal_weights,
    _fit_propensity_model,
    build_representation,
    prepare_matching_split,
)
from run_matching_experiment import (
    _match_one_method,
    _pca_mahalanobis_coordinates,
    _test_propensity_coordinates,
)

MATCHING_FOLDS = 5


def _read_current_winners(root: Path, prefix_dimensions: int, manifest: dict[str, Any]):
    """Return each start's best candidate among all valid saved checkpoints."""
    shard_root = root / "shards"
    checkpoints = sorted(
        shard_root.glob(f"prefix{prefix_dimensions}_shard*/checkpoint.json")
    )
    best: dict[str, dict[str, Any] | None] = {start: None for start in STARTS}
    checkpointed_candidates = 0
    checkpointed_shards = 0

    for path in checkpoints:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Could not read checkpoint {path}: {exc}") from exc
        signature = state.get("signature", {})
        if signature.get("prepared_signature") != manifest.get("prepared_signature"):
            raise RuntimeError(f"Checkpoint belongs to a different prepared run: {path}")
        if int(signature.get("prefix_dimensions", -1)) != prefix_dimensions:
            raise RuntimeError(f"Checkpoint has a different shard partition: {path}")
        shard_index = int(signature.get("shard_index", -1))
        next_index = int(state.get("next_suffix_index", 0))
        if next_index <= 0:
            continue
        checkpointed_shards += 1
        checkpointed_candidates += next_index

        for start in STARTS:
            row = state.get("best_by_start", {}).get(start)
            if row is None:
                continue
            candidate = dict(row)
            candidate["checkpoint_shard_index"] = shard_index
            current = best[start]
            candidate_key = (
                float(candidate["validation_gap_g"]),
                float(candidate["training_gap_g"]),
                int(candidate["candidate_index"]),
            )
            if current is None or candidate_key < (
                float(current["validation_gap_g"]),
                float(current["training_gap_g"]),
                int(current["candidate_index"]),
            ):
                best[start] = candidate

    if not checkpointed_shards or any(best[start] is None for start in STARTS):
        raise RuntimeError(
            "No usable checkpointed candidates were found for both starts. "
            "Confirm that at least one shard has saved a checkpoint."
        )
    return best, checkpointed_shards, checkpointed_candidates


def _match_from_weights(
    prepared: dict[str, Any], weights: dict[str, float], name: str, fold: int
) -> dict[str, Any]:
    """Run one weighted generalized-Mahalanobis method and return diagnostics."""
    transform = prepared["transform"]
    if PROPENSITY_SCORE_WEIGHT_FIELD in weights:
        diagonal, _ = _ps_augmented_diagonal_weights(weights, transform)
        coordinates = prepared["whitened_augmented"] * np.sqrt(diagonal)[None, :]
    else:
        diagonal = transform.diagonal_field_weights(weights)
        coordinates = prepared["features"] @ transform.distance_factor(diagonal)
    treated_mask = prepared["treated_mask"]
    coordinate_pair = (coordinates[treated_mask], coordinates[~treated_mask])
    return _match_one_method(
        prepared["frame"],
        transform,
        np.ones(len(transform.feature_names), dtype=np.float64),
        name,
        fold,
        test_coordinates=coordinate_pair,
        test_features=prepared["features"],
    )


def _match_from_coordinates(
    prepared: dict[str, Any], coordinates: tuple[np.ndarray, np.ndarray], name: str, fold: int
) -> dict[str, Any]:
    return _match_one_method(
        prepared["frame"],
        prepared["transform"],
        np.ones(len(prepared["transform"].feature_names), dtype=np.float64),
        name,
        fold,
        test_coordinates=coordinates,
        test_features=prepared["features"],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--prefix-dimensions", type=int, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    root = args.prepared_dir.resolve()
    output = args.output_dir.resolve()
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        parser.error(f"Prepared manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("format_version") != 2 or manifest.get("matching_groups_n") != MATCHING_FOLDS:
        parser.error("Expected the five-fold 95/5 grid-search prepared directory.")
    if not 1 <= args.prefix_dimensions <= len(manifest["grid_fields"]):
        parser.error("--prefix-dimensions is outside the grid dimension count")
    if output.exists():
        parser.error(f"Output directory already exists: {output}")

    winners, checkpointed_shards, checkpointed_candidates = _read_current_winners(
        root, args.prefix_dimensions, manifest
    )
    with (root / "llm_weights.pkl").open("rb") as stream:
        llm_weights = pickle.load(stream)
    llm_covariates = {field: float(llm_weights[field]) for field in FIELD_ORDER}
    identity_covariates = {field: 1.0 for field in FIELD_ORDER}
    identity_ps = {**identity_covariates, PROPENSITY_SCORE_WEIGHT_FIELD: 1.0}

    models: dict[str, tuple[str, dict[str, float] | None]] = {
        "propensity_score_logit": ("ps_logit", None),
        "identity_covariates_only": ("weights", identity_covariates),
        "identity_ps_augmented": ("weights", identity_ps),
        "llm_covariates_only": ("weights", llm_covariates),
        "llm_ps_augmented": ("weights", llm_weights),
        "pca_covariates_only": ("pca_covariates", None),
        "pca_ps_augmented": ("pca_ps", None),
        "grid_identity_current_best_ps_augmented": (
            "weights", winners["identity"]["weights"]
        ),
        "grid_llm_current_best_ps_augmented": ("weights", winners["llm"]["weights"]),
    }

    reference_att = float(manifest["reference_aipw_att_g"])
    result_rows: list[dict[str, Any]] = []
    for fold in range(1, MATCHING_FOLDS + 1):
        test_path = root / f"fold_{fold}" / "test.pkl"
        if not test_path.is_file():
            raise FileNotFoundError(f"Missing test fold: {test_path}")
        with test_path.open("rb") as stream:
            test_frame = pickle.load(stream)
        prepared = prepare_matching_split(f"fold_{fold}_test", test_frame, use_ps=True)

        # Reuse one fold-specific propensity fit for PSM and PCA+PS.
        propensity_coefficients = _fit_propensity_model(
            test_frame, prepared["transform"]
        )
        ps_coordinates = _test_propensity_coordinates(
            test_frame,
            prepared["transform"],
            propensity_coefficients,
            test_features=prepared["features"],
        )
        ps_representation, _, _ = build_representation(
            prepared["features"], propensity_coefficients
        )
        pca_covariate_coordinates, _, _ = _pca_mahalanobis_coordinates(
            prepared["features"],
            test_frame["treatment_binary"].to_numpy(dtype=np.int8),
            expected_feature_count=prepared["features"].shape[1],
        )
        pca_ps_coordinates, _, _ = _pca_mahalanobis_coordinates(
            ps_representation,
            test_frame["treatment_binary"].to_numpy(dtype=np.int8),
            expected_feature_count=ps_representation.shape[1],
        )

        for model, (kind, weights) in models.items():
            if kind == "weights":
                assert weights is not None
                result = _match_from_weights(prepared, weights, model, fold)
            elif kind == "ps_logit":
                result = _match_from_coordinates(prepared, ps_coordinates, model, fold)
            elif kind == "pca_covariates":
                result = _match_from_coordinates(
                    prepared, pca_covariate_coordinates, model, fold
                )
            else:
                result = _match_from_coordinates(prepared, pca_ps_coordinates, model, fold)

            matched_att = float(result["test_att_g"])
            error = matched_att - reference_att
            result_rows.append({
                "model": model,
                "fold": fold,
                "test_rows": int(len(test_frame)),
                "test_treated_n": int(test_frame["treatment_binary"].sum()),
                "matched_att_g": matched_att,
                "reference_aipw_att_g": reference_att,
                "error_vs_reference_aipw_g": error,
                "absolute_error_g": abs(error),
                "max_abs_smd_after": float(result["max_abs_smd_after"]),
            })
        print(f"Scored fold {fold}/{MATCHING_FOLDS} ({len(test_frame):,} rows).", flush=True)

    summary_rows = []
    for model in models:
        rows = [row for row in result_rows if row["model"] == model]
        errors = [float(row["error_vs_reference_aipw_g"]) for row in rows]
        abs_errors = [abs(error) for error in errors]
        summary_rows.append({
            "model": model,
            "folds_n": len(rows),
            "mean_matched_att_g": mean(float(row["matched_att_g"]) for row in rows),
            "test_rmse_vs_reference_g": math.sqrt(mean(error * error for error in errors)),
            "mean_absolute_error_g": mean(abs_errors),
            "sd_absolute_error_g": stdev(abs_errors) if len(abs_errors) > 1 else 0.0,
            "mean_max_abs_smd_after": mean(float(row["max_abs_smd_after"]) for row in rows),
        })

    output.mkdir(parents=True)
    with (output / "test_results_by_fold.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(result_rows[0]))
        writer.writeheader()
        writer.writerows(result_rows)
    with (output / "test_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summary_rows[0]))
        writer.writeheader()
        writer.writerows(summary_rows)

    metadata = {
        "purpose": "exploratory_intermediate_checkpoint_test",
        "prepared_signature": manifest["prepared_signature"],
        "prepared_dir": str(root),
        "output_dir": str(output),
        "reference_aipw_att_g": reference_att,
        "checkpointed_shards_n": checkpointed_shards,
        "checkpointed_candidate_combinations_n": checkpointed_candidates,
        "prefix_dimensions": args.prefix_dimensions,
        "best_by_start": winners,
        "test_folds_n": MATCHING_FOLDS,
        "test_folds_matched_separately": True,
        "test_samples_previously_inspected": True,
        "interpretation": "Exploratory only; the five fold-level ATT errors are compared with the shared AIPW reference, not known causal truth.",
    }
    (output / "intermediate_metadata.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )

    print(f"AIPW reference: {reference_att:.3f} g", flush=True)
    for row in sorted(summary_rows, key=lambda value: value["test_rmse_vs_reference_g"]):
        print(
            f"{row['model']}: RMSE={row['test_rmse_vs_reference_g']:.3f} g; "
            f"mean absolute gap={row['mean_absolute_error_g']:.3f} g",
            flush=True,
        )
    print(f"Results: {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
