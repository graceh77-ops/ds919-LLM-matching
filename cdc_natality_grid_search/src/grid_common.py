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
MULTIPLIERS = (0.1, 0.5, 1.0, 2.0, 10.0)
STARTS = ("identity", "llm")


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


def _partition_batches(
    input_path: Path, seed: int, matching_fraction: float
) -> Iterable[tuple[pd.DataFrame, np.ndarray]]:
    """Repeatably label rows as matching-pool (True) or reference-pool (False)."""
    rng = np.random.default_rng(seed)
    for frame in _read_input_chunks(input_path):
        matching = rng.random(len(frame)) < matching_fraction
        yield frame, matching


def split_reference_and_sample_matching_pool(
    input_path: Path,
    matching_fraction: float,
    pilot_rows: int,
    seed: int,
) -> tuple[Callable[[], Iterable[pd.DataFrame]], dict[str, int], pd.DataFrame]:
    """Stream the reference complement and sample only from the matching pool."""
    if not 0 < matching_fraction < 1:
        raise ValueError("matching_fraction must be between 0 and 1.")
    reference_rows = reference_treated = matching_rows = 0
    priorities = np.empty(0, dtype=np.float64)
    selected_ids = np.empty(0, dtype=np.int64)
    reservoir_rng = np.random.default_rng(seed + 1)

    for frame, matching_mask in _partition_batches(input_path, seed, matching_fraction):
        treatment = frame["treatment_binary"].to_numpy(dtype=np.int8)
        if not np.isin(treatment, (0, 1)).all():
            raise ValueError("treatment_binary must contain only 0 and 1.")
        reference_mask = ~matching_mask
        reference_rows += int(reference_mask.sum())
        reference_treated += int(treatment[reference_mask].sum())
        matching_rows += int(matching_mask.sum())

        ids = frame.loc[matching_mask, "record_number"].to_numpy(dtype=np.int64)
        new_priorities = reservoir_rng.random(len(ids))
        combined_priorities = np.concatenate((priorities, new_priorities))
        combined_ids = np.concatenate((selected_ids, ids))
        if len(combined_ids) > pilot_rows:
            keep = np.argpartition(combined_priorities, pilot_rows - 1)[:pilot_rows]
            priorities = combined_priorities[keep]
            selected_ids = combined_ids[keep]
        else:
            priorities = combined_priorities
            selected_ids = combined_ids

    if matching_rows < pilot_rows:
        raise ValueError(f"The matching pool has only {matching_rows:,} rows; requested {pilot_rows:,}.")
    reference_counts = {
        "rows": reference_rows,
        "treated": reference_treated,
        "controls": reference_rows - reference_treated,
        "matching_pool_rows": matching_rows,
    }
    id_set = set(selected_ids.tolist())
    sample_frames = []
    for frame, matching_mask in _partition_batches(input_path, seed, matching_fraction):
        selected = matching_mask & frame["record_number"].isin(id_set).to_numpy()
        if selected.any():
            sample_frames.append(frame.loc[selected].copy())
    sample = pd.concat(sample_frames, ignore_index=True)
    if len(sample) != pilot_rows or sample["record_number"].duplicated().any():
        raise RuntimeError("Failed to extract the requested unique matching-pool pilot sample.")

    def reference_batches() -> Iterable[pd.DataFrame]:
        for frame, matching_mask in _partition_batches(input_path, seed, matching_fraction):
            rows = frame.loc[~matching_mask]
            if not rows.empty:
                yield rows.reset_index(drop=True)

    return reference_batches, reference_counts, sample


def split_matching_pilot(sample: pd.DataFrame, seed: int) -> dict[str, pd.DataFrame]:
    """Stratify the matching-only pilot 60/20/20 by treatment and birth year."""
    rng = np.random.default_rng(seed)
    indices: dict[str, list[int]] = {name: [] for name in ("train", "validation", "test")}
    for key, group in sample.groupby(["treatment_binary", "birth_year"], sort=True, observed=True):
        shuffled = rng.permutation(group.index.to_numpy(dtype=np.int64))
        n_train = int(round(0.6 * len(shuffled)))
        n_validation = int(round(0.2 * len(shuffled)))
        if min(n_train, n_validation, len(shuffled) - n_train - n_validation) < 1:
            raise ValueError(f"Pilot sample too small for treatment-by-year stratum {key}.")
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
