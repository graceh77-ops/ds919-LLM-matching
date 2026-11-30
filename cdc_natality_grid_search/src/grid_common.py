"""Shared CDC Natality data preparation and matching helpers."""

from __future__ import annotations

import hashlib
import json
import pickle
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
CDC_SOURCE = REPO_ROOT / "cdc natality" / "src"
sys.path.insert(0, str(CDC_SOURCE))

from matching_distance import (  # noqa: E402
    FIELD_ORDER,
    estimate_att,
    fit_natality_transform,
    nearest_neighbor_with_replacement,
)
from ps_augmented_matching.coordinates import build_representation  # noqa: E402
from run_matching_experiment import (  # noqa: E402
    DEFAULT_INPUT,
    PROPENSITY_SCORE_WEIGHT_FIELD,
    _fit_propensity_model,
    _fit_reference_control_outcome,
    _ps_augmented_diagonal_weights,
    _read_input_chunks,
    _reference_aipw_estimates,
)

DEFAULT_WEIGHTS = (
    REPO_ROOT
    / "cdc natality"
    / "results"
    / "ps_augmented_matching"
    / "deepseek_api"
    / "20261102T060435Z"
    / "weights.json"
)
MULTIPLIERS = (0.1, 1.0, 10.0)
STARTS = ("identity", "llm")
MATCHING_FOLDS = 5
MATCHING_FRACTION = 0.05


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _atomic_pickle(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as stream:
        pickle.dump(value, stream, protocol=pickle.HIGHEST_PROTOCOL)
    temporary.replace(path)


def read_weights(path: Path) -> dict[str, float]:
    values = json.loads(path.read_text(encoding="utf-8-sig"))
    expected = set(FIELD_ORDER) | {PROPENSITY_SCORE_WEIGHT_FIELD}
    if not isinstance(values, dict) or set(values) != expected:
        raise ValueError("The PS augmented weights file must contain the 11 covariates plus PROPENSITY_SCORE.")
    weights = {str(key): float(value) for key, value in values.items()}
    if not np.isfinite(list(weights.values())).all() or min(weights.values()) <= 0:
        raise ValueError("All twelve starting weights must be finite and positive.")
    return weights


def _partition_batches(input_path: Path, seed: int) -> Iterable[tuple[pd.DataFrame, np.ndarray]]:
    """Assign disjoint, approximately 1% matching groups; label reference rows -1."""
    rng = np.random.default_rng(seed)
    for frame in _read_input_chunks(input_path):
        u = rng.random(len(frame))
        group = np.full(len(frame), -1, dtype=np.int8)
        matching = u < MATCHING_FRACTION
        group[matching] = np.floor(u[matching] * 100).astype(np.int8)
        yield frame, group


def split_reference_and_five_matching_groups(
    input_path: Path, seed: int
) -> tuple[Callable[[], Iterable[pd.DataFrame]], dict[str, int], list[pd.DataFrame]]:
    """Use ~95% as reference and retain five disjoint ~1% matching groups."""
    reference_rows = reference_treated = 0
    group_counts = [0] * MATCHING_FOLDS
    group_treated = [0] * MATCHING_FOLDS
    for frame, group in _partition_batches(input_path, seed):
        treatment = frame["treatment_binary"].to_numpy(dtype=np.int8)
        if not np.isin(treatment, (0, 1)).all():
            raise ValueError("treatment_binary must contain only 0 and 1.")
        reference_mask = group < 0
        reference_rows += int(reference_mask.sum())
        reference_treated += int(treatment[reference_mask].sum())
        for fold in range(MATCHING_FOLDS):
            mask = group == fold
            group_counts[fold] += int(mask.sum())
            group_treated[fold] += int(treatment[mask].sum())
    reference_counts = {
        "rows": reference_rows,
        "treated": reference_treated,
        "controls": reference_rows - reference_treated,
        "matching_pool_rows": int(sum(group_counts)),
        "matching_group_rows": group_counts,
        "matching_group_treated": group_treated,
    }

    group_frames: list[list[pd.DataFrame]] = [[] for _ in range(MATCHING_FOLDS)]
    for frame, group in _partition_batches(input_path, seed):
        for fold in range(MATCHING_FOLDS):
            selected = group == fold
            if selected.any():
                group_frames[fold].append(frame.loc[selected].copy())
    groups = [pd.concat(parts, ignore_index=True) for parts in group_frames]
    if any(len(group) != group_counts[i] for i, group in enumerate(groups)):
        raise RuntimeError("Matching group extraction did not reproduce the partition counts.")

    def reference_batches() -> Iterable[pd.DataFrame]:
        for frame, group in _partition_batches(input_path, seed):
            rows = frame.loc[group < 0]
            if not rows.empty:
                yield rows.reset_index(drop=True)

    return reference_batches, reference_counts, groups


def split_matching_group(sample: pd.DataFrame, seed: int) -> dict[str, pd.DataFrame]:
    """Stratify one matching group 60/20/20 by treatment and birth year."""
    rng = np.random.default_rng(seed)
    indices: dict[str, list[int]] = {name: [] for name in ("train", "validation", "test")}
    for key, group in sample.groupby(["treatment_binary", "birth_year"], sort=True, observed=True):
        shuffled = rng.permutation(group.index.to_numpy(dtype=np.int64))
        n_train = int(round(0.6 * len(shuffled)))
        n_validation = int(round(0.2 * len(shuffled)))
        if min(n_train, n_validation, len(shuffled) - n_train - n_validation) < 1:
            raise ValueError(f"Matching group too small for treatment-by-year stratum {key}.")
        indices["train"].extend(shuffled[:n_train].tolist())
        indices["validation"].extend(shuffled[n_train:n_train + n_validation].tolist())
        indices["test"].extend(shuffled[n_train + n_validation:].tolist())
    return {
        name: sample.loc[sorted(rows)].reset_index(drop=True)
        for name, rows in indices.items()
    }


def prepare_matching_split(name: str, frame: pd.DataFrame, use_ps: bool = True) -> dict[str, Any]:
    transform = fit_natality_transform(frame)
    features = transform.transform(frame)
    prepared: dict[str, Any] = {
        "name": name,
        "frame": frame,
        "transform": transform,
        "features": features,
        "treatment": frame["treatment_binary"].to_numpy(dtype=np.int8),
        "treated_mask": frame["treatment_binary"].to_numpy(dtype=np.int8) == 1,
    }
    if use_ps:
        propensity_coefficients = _fit_propensity_model(frame, transform)
        representation, inverse_root, diagnostics = build_representation(features, propensity_coefficients)
        prepared["whitened_augmented"] = np.ascontiguousarray(representation @ inverse_root)
        prepared["ps_diagnostics"] = diagnostics
    return prepared


def matching_att(prepared: Mapping[str, Any], weights: Mapping[str, float]) -> float:
    frame = prepared["frame"]
    treatment = prepared["treatment"]
    treated_mask = prepared["treated_mask"]
    controls = frame.loc[~treated_mask]
    treated = frame.loc[treated_mask]
    if PROPENSITY_SCORE_WEIGHT_FIELD in weights:
        diagonal, _ = _ps_augmented_diagonal_weights(dict(weights), prepared["transform"])
        coordinates = prepared["whitened_augmented"] * np.sqrt(diagonal)[None, :]
    else:
        diagonal = prepared["transform"].diagonal_field_weights(dict(weights))
        coordinates = prepared["features"] @ prepared["transform"].distance_factor(diagonal)
    match = nearest_neighbor_with_replacement(
        coordinates[treated_mask],
        coordinates[~treated_mask],
        controls["record_number"].to_numpy(dtype=np.int64),
    )
    return float(estimate_att(
        treated["birthweight_g"].to_numpy(dtype=np.float64),
        controls["birthweight_g"].to_numpy(dtype=np.float64),
        match,
    ))


def gap_to_reference(prepared: Mapping[str, Any], weights: Mapping[str, float], reference_att: float) -> float:
    return abs(matching_att(prepared, weights) - reference_att)


def candidate_weights(
    base_weights: Mapping[str, float], fields: list[str], multipliers_by_field: Mapping[str, float]
) -> dict[str, float]:
    values = {field: float(value) for field, value in base_weights.items()}
    for field in fields:
        values[field] *= float(multipliers_by_field[field])
    return values


def estimate_reference_aipw(
    reference_source: Callable[[], Iterable[pd.DataFrame]], counts: Mapping[str, int]
) -> tuple[float, dict[str, Any]]:
    transform = fit_natality_transform(reference_source, cohort_size=int(counts["rows"]))
    propensity = _fit_propensity_model(
        reference_source,
        transform,
        cohort_size=int(counts["rows"]),
        treated_count=int(counts["treated"]),
    )
    outcome = _fit_reference_control_outcome(
        reference_source,
        transform,
        control_count=int(counts["controls"]),
    )
    estimates = _reference_aipw_estimates(
        reference_source,
        transform,
        propensity,
        outcome,
        cohort_size=int(counts["rows"]),
        treated_count=int(counts["treated"]),
        control_count=int(counts["controls"]),
    )
    return float(estimates["reference_aipw_att_g"]), estimates


def prepared_signature(manifest: Mapping[str, Any]) -> str:
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
