"""Run a checkpointed, resumable coordinate-wise search on prepared CDC folds.

Each coordinate is set to one of the configured absolute multipliers of its
identity or LLM starting weight. Training folds select each coordinate value;
validation folds select the best completed sweep. Test folds are used only once
for final evaluation.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import pickle
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from grid_common import (
    MATCHING_FOLDS,
    STARTS,
    _atomic_json,
    gap_to_reference,
    matching_att,
    prepare_matching_split,
)


def evaluate_folds(folds: list[dict[str, Any]], weights: dict[str, float], ref: float) -> tuple[float, list[float]]:
    gaps = [gap_to_reference(fold, weights, ref) for fold in folds]
    return mean(gaps), gaps


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--max-sweeps", type=int, default=5)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--multipliers", type=float, nargs="+", default=[0.1, 1.0, 10.0])
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.max_sweeps < 1 or args.workers < 1 or not args.multipliers:
        parser.error("max-sweeps/workers must be positive and multipliers cannot be empty")

    root = args.prepared_dir.resolve()
    output = args.output_dir.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format_version") != 2 or manifest.get("matching_groups_n") != MATCHING_FOLDS:
        parser.error("Prepared data is not the five-fold 95/5 experiment format")
    fields = list(manifest["grid_fields"])
    reference = float(manifest["reference_aipw_att_g"])
    levels = [float(value) for value in args.multipliers]
    if any(value <= 0 for value in levels):
        parser.error("multipliers must be positive")
    if not args.resume and output.exists():
        parser.error(f"Output directory already exists: {output}; use --resume to continue it")
    if args.resume and not output.is_dir():
        parser.error(f"Cannot resume; output directory does not exist: {output}")
    output.mkdir(parents=True, exist_ok=True)

    train_folds: list[dict[str, Any]] = []
    validation_folds: list[dict[str, Any]] = []
    for i in range(MATCHING_FOLDS):
        fold = root / f"fold_{i + 1}"
        with (fold / "train.pkl").open("rb") as stream:
            train_folds.append(pickle.load(stream))
        with (fold / "validation.pkl").open("rb") as stream:
            validation_folds.append(pickle.load(stream))

    history_path = output / "coordinate_history.csv"
    checkpoint_path = output / "progress.json"
    history_fields = [
        "start", "sweep", "field", "multiplier", "training_gap_g",
        "validation_gap_after_sweep_g", "selected",
    ]
    base_weights: dict[str, dict[str, float]] = {
        "identity": {field: 1.0 for field in fields},
        "llm": {field: float(manifest["starting_weights"][field]) for field in fields},
    }
    signature = {
        "prepared_signature": manifest["prepared_signature"],
        "max_sweeps": args.max_sweeps,
        "multipliers": levels,
        "fields": fields,
        "starts": list(STARTS),
    }
    if args.resume:
        if not checkpoint_path.is_file():
            parser.error(f"Cannot resume; checkpoint not found: {checkpoint_path}")
        state = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if state.get("signature") != signature:
            parser.error("Checkpoint does not match the prepared data or search settings")
        if state.get("status") == "complete":
            print(f"Already complete: {output}", flush=True)
            return 0
        history = list(state.get("history", []))
        # Rebuild the human-readable CSV from the authoritative checkpoint in
        # case the previous job stopped between checkpoint and CSV writes.
        _write_history(history_path, history, history_fields)
    else:
        history = []
        state = {
            "status": "running",
            "signature": signature,
            "start": STARTS[0],
            "sweep": 1,
            "field_index": 0,
            "current_weights": base_weights[STARTS[0]],
            "best_validation_snapshot": None,
            "selected_by_start": {},
            "history": history,
        }
        _save_checkpoint(checkpoint_path, history_path, state, history, history_fields)

    # The checkpoint is written after each field. A killed job may repeat only
    # the field it was evaluating; all earlier coordinate choices are retained.
    while state["status"] in {"running", "testing"}:
        if state["status"] == "running":
            start = state["start"]
            sweep = int(state["sweep"])
            field_index = int(state["field_index"])
            current = dict(state["current_weights"])
            best_snapshot = state.get("best_validation_snapshot")

            if field_index < len(fields):
                field = fields[field_index]
                option_weights = []
                for multiplier in levels:
                    candidate = dict(current)
                    candidate[field] = base_weights[start][field] * multiplier
                    option_weights.append((multiplier, candidate))
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    train_results = list(pool.map(
                        lambda pair: evaluate_folds(train_folds, pair[1], reference),
                        option_weights,
                    ))
                options = [
                    (train_results[i][0], option_weights[i][0], option_weights[i][1])
                    for i in range(len(option_weights))
                ]
                train_gap, multiplier, current = min(options, key=lambda item: (item[0], item[1]))
                for option_gap, option_multiplier, _ in options:
                    history.append({
                        "start": start,
                        "sweep": sweep,
                        "field": field,
                        "multiplier": option_multiplier,
                        "training_gap_g": option_gap,
                        "validation_gap_after_sweep_g": "",
                        "selected": option_multiplier == multiplier,
                    })
                state.update({
                    "field_index": field_index + 1,
                    "current_weights": current,
                    "history": history,
                })
                _save_checkpoint(checkpoint_path, history_path, state, history, history_fields)
                print(
                    f"{start}: sweep {sweep}, finished {field}; selected multiplier={multiplier:g}, "
                    f"training gap={train_gap:.3f} g",
                    flush=True,
                )
                continue

            validation_gap, validation_by_fold = evaluate_folds(validation_folds, current, reference)
            for row in reversed(history):
                if row["start"] == start and row["sweep"] == sweep:
                    row["validation_gap_after_sweep_g"] = validation_gap
                else:
                    break
            snapshot = {
                "sweep": sweep,
                "weights": current,
                "validation_gap_g": validation_gap,
                "validation_fold_gaps_g": validation_by_fold,
            }
            if best_snapshot is None or validation_gap < best_snapshot["validation_gap_g"]:
                best_snapshot = snapshot
            print(
                f"{start}: completed sweep {sweep}; validation gap={validation_gap:.3f} g; "
                f"best validation gap={best_snapshot['validation_gap_g']:.3f} g",
                flush=True,
            )

            selected = dict(state.get("selected_by_start", {}))
            if sweep < args.max_sweeps:
                state.update({
                    "sweep": sweep + 1,
                    "field_index": 0,
                    "current_weights": current,
                    "best_validation_snapshot": best_snapshot,
                })
            else:
                selected[start] = best_snapshot
                if start == STARTS[0]:
                    next_start = STARTS[1]
                    state.update({
                        "start": next_start,
                        "sweep": 1,
                        "field_index": 0,
                        "current_weights": base_weights[next_start],
                        "best_validation_snapshot": None,
                        "selected_by_start": selected,
                    })
                else:
                    state.update({"status": "testing", "selected_by_start": selected})
            state["history"] = history
            _save_checkpoint(checkpoint_path, history_path, state, history, history_fields)
            continue

        # A restart during final held-out scoring safely repeats that small phase.
        selected = state["selected_by_start"]
        state["status"] = "testing"
        _save_checkpoint(checkpoint_path, history_path, state, history, history_fields)
        break

    selected = state["selected_by_start"]
    current_weights = {
        start: dict(selected[start]["weights"]) for start in STARTS
    }

    test_models = {
        "identity_baseline": base_weights["identity"],
        "llm_baseline": base_weights["llm"],
        "identity_coordinate_selected": current_weights["identity"],
        "llm_coordinate_selected": current_weights["llm"],
    }
    test_rows = []
    for i in range(MATCHING_FOLDS):
        with (root / f"fold_{i + 1}" / "test.pkl").open("rb") as stream:
            frame = pickle.load(stream)
        test = prepare_matching_split(f"fold_{i + 1}_test", frame, use_ps=True)
        for model, weights in test_models.items():
            estimate = matching_att(test, weights)
            error = estimate - reference
            test_rows.append({
                "model": model,
                "fold": i + 1,
                "matched_att_g": estimate,
                "reference_aipw_att_g": reference,
                "error_vs_reference_aipw_g": error,
                "absolute_error_g": abs(error),
                "test_rows": len(frame),
                "test_treated_n": int(frame["treatment_binary"].sum()),
            })

    _write_history(history_path, history, history_fields)
    _write_rows(output / "test_results_by_fold.csv", test_rows)
    summaries = []
    for model in test_models:
        rows = [row for row in test_rows if row["model"] == model]
        errors = [float(row["error_vs_reference_aipw_g"]) for row in rows]
        abs_errors = [abs(value) for value in errors]
        summaries.append({
            "model": model,
            "folds_n": len(rows),
            "mean_matched_att_g": mean(float(row["matched_att_g"]) for row in rows),
            "test_rmse_vs_reference_g": math.sqrt(mean(value * value for value in errors)),
            "mean_absolute_error_g": mean(abs_errors),
            "sd_absolute_error_g": stdev(abs_errors) if len(abs_errors) > 1 else 0.0,
        })
    _write_rows(output / "test_summary.csv", summaries)
    _atomic_json(output / "coordinate_results.json", {
        "status": "complete",
        "prepared_signature": manifest["prepared_signature"],
        "reference_aipw_att_g": reference,
        "fields": fields,
        "multipliers": levels,
        "max_sweeps": args.max_sweeps,
        "selected_by_start": selected,
        "test_summary": summaries,
        "test_used_during_search": False,
        "pseudo_ground_truth_note": "AIPW estimated on the disjoint ~95% reference partition; it is not known causal truth.",
    })
    state["status"] = "complete"
    state["selected_by_start"] = selected
    state["history"] = history
    _save_checkpoint(checkpoint_path, history_path, state, history, history_fields)
    print(f"Coordinate search complete. Results: {output}", flush=True)
    return 0


def _write_history(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _save_checkpoint(
    checkpoint_path: Path,
    history_path: Path,
    state: dict[str, Any],
    history: list[dict[str, Any]],
    history_fields: list[str],
) -> None:
    state["history"] = history
    _write_history(history_path, history, history_fields)
    _atomic_json(checkpoint_path, state)


if __name__ == "__main__":
    raise SystemExit(main())
