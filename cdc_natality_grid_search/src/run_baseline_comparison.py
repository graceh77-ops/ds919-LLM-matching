"""Evaluate fixed CDC matching baselines on the prepared five-fold design."""

from __future__ import annotations

import argparse
import csv
import json
import math
import pickle
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean, stdev
from typing import Any

import numpy as np

from grid_common import (
    FIELD_ORDER,
    MATCHING_FOLDS,
    PROPENSITY_SCORE_WEIGHT_FIELD,
    _atomic_json,
)
from matching_distance import (
    estimate_att,
    fit_natality_transform,
    nearest_neighbor_with_replacement,
)
from ps_augmented_matching.coordinates import build_representation
from run_matching_experiment import (
    _covariate_balance_smds,
    _fit_propensity_model,
    _pca_mahalanobis_coordinates,
    _ps_augmented_diagonal_weights,
    _test_propensity_coordinates,
)


def prepare_split(frame, llm_weight_sets):
    """Fit matching-side transforms using only this train/validation/test split."""
    transform = fit_natality_transform(frame)
    features = transform.transform(frame)
    treatment = frame["treatment_binary"].to_numpy(dtype=np.int8)
    coefficients = _fit_propensity_model(frame, transform)
    ps_representation, ps_inverse_root, ps_diagnostics = build_representation(
        features, coefficients
    )
    ps_whitened = np.ascontiguousarray(ps_representation @ ps_inverse_root)
    treated_mask = treatment == 1

    identity_cov = transform.diagonal_field_weights()
    identity_ps_weights = {field: 1.0 for field in FIELD_ORDER}
    identity_ps_weights[PROPENSITY_SCORE_WEIGHT_FIELD] = 1.0
    identity_ps_diagonal, _ = _ps_augmented_diagonal_weights(
        identity_ps_weights, transform
    )

    pca_cov, pca_cov_components, pca_cov_variance = _pca_mahalanobis_coordinates(
        features, treatment, expected_feature_count=len(transform.feature_names)
    )
    pca_ps, pca_ps_components, pca_ps_variance = _pca_mahalanobis_coordinates(
        ps_representation,
        treatment,
        expected_feature_count=len(transform.feature_names) + 1,
    )
    ps_logit = _test_propensity_coordinates(
        frame, transform, coefficients, test_features=features
    )

    def split_coords(matrix):
        return matrix[treated_mask], matrix[~treated_mask]

    coordinates = {
        "identity_covariates_only": split_coords(
            features @ transform.distance_factor(identity_cov)
        ),
        "pca_covariates_only": pca_cov,
        "propensity_score_logit": ps_logit,
        "identity_ps_augmented": split_coords(
            ps_whitened * np.sqrt(identity_ps_diagonal)[None, :]
        ),
        "pca_ps_augmented": pca_ps,
    }
    normalized_llm_weights = {}
    for label, llm_weights in llm_weight_sets.items():
        safe_label = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower()
        llm_cov_weights = {field: float(llm_weights[field]) for field in FIELD_ORDER}
        llm_cov = transform.diagonal_field_weights(llm_cov_weights)
        llm_column_normalized = transform.column_normalized_field_weights(llm_cov_weights)
        llm_ps_diagonal, normalized_scores = _ps_augmented_diagonal_weights(
            llm_weights, transform
        )
        coordinates[f"llm_{safe_label}_covariates_only"] = split_coords(
            features @ transform.distance_factor(llm_cov)
        )
        coordinates[f"llm_{safe_label}_column_normalized_sensitivity"] = split_coords(
            features @ transform.distance_factor(llm_column_normalized)
        )
        coordinates[f"llm_{safe_label}_ps_augmented"] = split_coords(
            ps_whitened * np.sqrt(llm_ps_diagonal)[None, :]
        )
        normalized_llm_weights[label] = normalized_scores

    return {
        "frame": frame,
        "treatment": treatment,
        "treated_mask": treated_mask,
        "coordinates": coordinates,
        "diagnostics": {
            "pca_covariates_components": pca_cov_components,
            "pca_covariates_retained_variance": pca_cov_variance,
            "pca_ps_augmented_components": pca_ps_components,
            "pca_ps_augmented_retained_variance": pca_ps_variance,
            "ps_augmented_covariance": ps_diagnostics,
            "llm_ps_normalized_weights": normalized_llm_weights,
        },
    }


def evaluate_method(prepared, method: str, reference_att: float, fold: int, split: str):
    frame = prepared["frame"]
    treated_mask = prepared["treated_mask"]
    treated = frame.loc[treated_mask]
    controls = frame.loc[~treated_mask]
    treated_coords, control_coords = prepared["coordinates"][method]
    matched = nearest_neighbor_with_replacement(
        treated_coords,
        control_coords,
        controls["record_number"].to_numpy(dtype=np.int64),
    )
    matched_att = float(estimate_att(
        treated["birthweight_g"].to_numpy(dtype=np.float64),
        controls["birthweight_g"].to_numpy(dtype=np.float64),
        matched,
    ))
    matched_controls = controls.iloc[matched.control_indices]
    smd_after = _covariate_balance_smds(treated, matched_controls)["max_abs_smd"]
    error = matched_att - reference_att
    return {
        "split": split,
        "fold": fold,
        "method": method,
        "matched_att_g": matched_att,
        "reference_aipw_att_g": reference_att,
        "error_vs_reference_aipw_g": error,
        "absolute_error_g": abs(error),
        "max_abs_smd_after": float(smd_after),
        "rows_n": int(len(frame)),
        "treated_n": int(treated_mask.sum()),
    }


def write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def read_weight_sets(specifications: list[str], default_weights: dict[str, Any]):
    """Load named 12-field weight files, or use the prepared run's start vector."""
    if not specifications:
        weight_sets = {"prepared_start": default_weights}
    else:
        weight_sets = {}
        for specification in specifications:
            if "=" not in specification:
                raise ValueError("Each --llm-weights value must have the form LABEL=JSON_PATH")
            label, path_text = specification.split("=", 1)
            label = label.strip()
            if not label or not re.fullmatch(r"[A-Za-z0-9_-]+", label):
                raise ValueError(f"Invalid weight-set label: {label!r}")
            if label in weight_sets:
                raise ValueError(f"Duplicate weight-set label: {label}")
            path = Path(path_text).expanduser().resolve()
            with path.open("r", encoding="utf-8") as stream:
                weight_sets[label] = json.load(stream)

    expected_keys = set(FIELD_ORDER) | {PROPENSITY_SCORE_WEIGHT_FIELD}
    safe_labels = [
        re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower()
        for label in weight_sets
    ]
    if len(set(safe_labels)) != len(safe_labels):
        raise ValueError("Weight-set labels must remain unique after conversion to output names.")
    for label, weights in weight_sets.items():
        if not isinstance(weights, dict) or set(weights) != expected_keys:
            raise ValueError(
                f"Weight set {label!r} must contain exactly the eleven covariates "
                "and PROPENSITY_SCORE."
            )
        numeric = np.asarray([float(weights[key]) for key in expected_keys], dtype=np.float64)
        if not np.isfinite(numeric).all() or (numeric < 0).any() or numeric.sum() <= 0:
            raise ValueError(f"Weight set {label!r} must have finite nonnegative scores, not all zero.")
    return weight_sets


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--llm-weights",
        action="append",
        default=[],
        metavar="LABEL=JSON_PATH",
        help=(
            "Named 12-score weight vector; repeat for each prompt variant. If omitted, "
            "the prepared experiment's starting weights are used."
        ),
    )
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")

    root = args.prepared_dir.resolve()
    output = args.output_dir.resolve()
    if output.exists():
        parser.error(f"Output directory already exists: {output}")
    output.mkdir(parents=True)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format_version") != 2 or manifest.get("matching_groups_n") != MATCHING_FOLDS:
        parser.error("Prepared data is not the five-fold 95/5 experiment format")
    reference_att = float(manifest["reference_aipw_att_g"])
    try:
        weight_sets = read_weight_sets(args.llm_weights, manifest["starting_weights"])
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    base_methods = [
        "identity_covariates_only",
        "pca_covariates_only",
        "propensity_score_logit",
        "identity_ps_augmented",
        "pca_ps_augmented",
    ]
    llm_methods = []
    for label in weight_sets:
        safe_label = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower()
        llm_methods.extend([
            f"llm_{safe_label}_covariates_only",
            f"llm_{safe_label}_column_normalized_sensitivity",
            f"llm_{safe_label}_ps_augmented",
        ])
    methods = [*base_methods, *llm_methods]
    rows = []
    diagnostics_by_fold = []
    for fold in range(1, MATCHING_FOLDS + 1):
        fold_dir = root / f"fold_{fold}"
        for split in ("train", "validation"):
            with (fold_dir / f"{split}.pkl").open("rb") as stream:
                cached = pickle.load(stream)
            frame = cached["frame"]
            del cached
            prepared = prepare_split(frame, weight_sets)
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                fold_rows = list(pool.map(
                    lambda method: evaluate_method(prepared, method, reference_att, fold, split),
                    methods,
                ))
            rows.extend(fold_rows)
            diagnostics_by_fold.append({
                "fold": fold,
                "split": split,
                **prepared["diagnostics"],
            })
            del prepared, frame

        with (fold_dir / "test.pkl").open("rb") as stream:
            frame = pickle.load(stream)
        prepared = prepare_split(frame, weight_sets)
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            fold_rows = list(pool.map(
                lambda method: evaluate_method(prepared, method, reference_att, fold, "test"),
                methods,
            ))
        rows.extend(fold_rows)
        diagnostics_by_fold.append({
            "fold": fold,
            "split": "test",
            **prepared["diagnostics"],
        })
        del prepared, frame
        print(f"Finished fixed matching baselines for fold {fold}/{MATCHING_FOLDS}.", flush=True)

    write_rows(output / "baseline_results_by_fold.csv", rows)
    summaries = []
    for split in ("train", "validation", "test"):
        for method in methods:
            method_rows = [r for r in rows if r["split"] == split and r["method"] == method]
            errors = [float(r["error_vs_reference_aipw_g"]) for r in method_rows]
            abs_errors = [abs(e) for e in errors]
            summaries.append({
                "split": split,
                "method": method,
                "folds_n": len(method_rows),
                "mean_matched_att_g": mean(float(r["matched_att_g"]) for r in method_rows),
                "mean_signed_error_g": mean(errors),
                "rmse_vs_reference_aipw_g": math.sqrt(mean(e * e for e in errors)),
                "mean_absolute_error_g": mean(abs_errors),
                "sd_absolute_error_g": stdev(abs_errors) if len(abs_errors) > 1 else 0.0,
                "mean_max_abs_smd_after": mean(float(r["max_abs_smd_after"]) for r in method_rows),
            })
    write_rows(output / "baseline_summary.csv", summaries)
    _atomic_json(output / "baseline_metadata.json", {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "prepared_dir": str(root),
        "reference_aipw_att_g": reference_att,
        "fixed_methods": methods,
        "method_definitions": {
            "identity_covariates_only": "equal-field generalized Mahalanobis distance on the eleven original covariates",
            "pca_covariates_only": "ordinary Mahalanobis matching after PCA of standardized original covariates, retaining 90% variance",
            "propensity_score_logit": "nearest-neighbor matching on fitted treatment-model logit scores only",
            "identity_ps_augmented": "equal weights on original covariates plus the appended predicted propensity probability, with full-covariance whitening",
            "pca_ps_augmented": "ordinary Mahalanobis matching after PCA of standardized covariates plus predicted propensity probability, retaining 90% variance",
        },
        "llm_method_definitions_by_weight_set": {
            label: {
                f"llm_{re.sub(r'[^A-Za-z0-9_]+', '_', label).strip('_').lower()}_covariates_only": "LLM field-weighted generalized Mahalanobis distance on the eleven original covariates",
                f"llm_{re.sub(r'[^A-Za-z0-9_]+', '_', label).strip('_').lower()}_column_normalized_sensitivity": "LLM field weights divided across each field's encoded columns before generalized Mahalanobis matching",
                f"llm_{re.sub(r'[^A-Za-z0-9_]+', '_', label).strip('_').lower()}_ps_augmented": "12 LLM field weights on original covariates plus the appended predicted propensity probability",
            }
            for label in weight_sets
        },
        "folds_n": MATCHING_FOLDS,
        "scored_splits": ["train", "validation", "test"],
        "llm_weights_by_set": weight_sets,
        "ps_note": "Propensity models are fitted within each scored fold using that fold's treatment and covariates, matching the grid's fold-specific preprocessing.",
        "test_note": "Methods are fixed in advance; test rows are scored once and are not used to select weights or methods.",
        "pseudo_ground_truth_note": "The AIPW reference is estimated on the disjoint ~95% partition; it is not known causal truth.",
        "fold_diagnostics": diagnostics_by_fold,
    })
    print(f"AIPW reference ATT: {reference_att:.3f} g", flush=True)
    for row in summaries:
        if row["split"] == "test":
            print(
                f"{row['method']}: test RMSE={row['rmse_vs_reference_aipw_g']:.3f} g; "
                f"mean absolute gap={row['mean_absolute_error_g']:.3f} g",
                flush=True,
            )
    print(f"Baseline outputs: {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
