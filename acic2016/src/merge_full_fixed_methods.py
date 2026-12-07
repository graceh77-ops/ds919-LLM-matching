"""Merge the per-setting ACIC fixed-method array results and summarize them."""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


BASELINES = [
    "identity_generalized_mahalanobis",
    "propensity_score_logit",
    "pca_mahalanobis",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path, required=True)
    args = parser.parse_args()
    root = args.run_root.resolve()
    result_parts = []
    reference_parts = []
    failure_parts = []
    expected_methods = None
    expected_weight_hashes = None
    setting_metadata = []
    for setting in range(1, 78):
        setting_dir = root / f"setting_{setting:02d}"
        metadata_path = setting_dir / "run_metadata.json"
        results_path = setting_dir / "complete_information.csv"
        refs_path = setting_dir / "replication_reference.csv"
        if not metadata_path.is_file() or not results_path.is_file() or not refs_path.is_file():
            raise FileNotFoundError(f"Setting {setting} outputs are incomplete: {setting_dir}")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete" or metadata.get("successful_replications") != 100:
            raise RuntimeError(f"Setting {setting} is not complete: {metadata.get('status')}")
        methods = set(metadata["methods"])
        if expected_methods is None:
            expected_methods = methods
        elif methods != expected_methods:
            raise RuntimeError(f"Setting {setting} has a different method list")
        hashes = metadata.get("weight_sha256_by_label")
        if expected_weight_hashes is None:
            expected_weight_hashes = hashes
        elif hashes != expected_weight_hashes:
            raise RuntimeError(f"Setting {setting} used different LLM weights")
        results = pd.read_csv(results_path)
        references = pd.read_csv(refs_path)
        if results["replication"].nunique() != 100 or len(references) != 100:
            raise RuntimeError(f"Setting {setting} does not contain 100 replications")
        expected_rows = 100 * len(expected_methods)
        if len(results) != expected_rows:
            raise RuntimeError(f"Setting {setting} has {len(results)} result rows, expected {expected_rows}")
        if set(results["method"].astype(str)) != expected_methods:
            raise RuntimeError(f"Setting {setting} result methods do not match its manifest")
        result_parts.append(results)
        reference_parts.append(references)
        failure_path = setting_dir / "failures.csv"
        if failure_path.is_file():
            failures = pd.read_csv(failure_path)
            if not failures.empty:
                failures["setting"] = setting
                failure_parts.append(failures)
        setting_metadata.append(metadata)

    results = pd.concat(result_parts, ignore_index=True)
    references = pd.concat(reference_parts, ignore_index=True)
    if results[["setting", "replication"]].drop_duplicates().shape[0] != 7700 or results["setting"].nunique() != 77:
        raise RuntimeError("Merged result does not contain all 7,700 unique setting-replications")

    summary = (
        results.groupby(["setting", "method"], as_index=False)
        .agg(
            replications_n=("replication", "nunique"),
            matched_att_mean=("matched_att", "mean"),
            matched_att_sd=("matched_att", "std"),
            bias_vs_realized_satt=("error_vs_realized_satt", "mean"),
            rmse_vs_realized_satt=("error_vs_realized_satt", lambda x: math.sqrt(float((x * x).mean()))),
            mean_absolute_error_vs_realized_satt=("absolute_error_vs_realized_satt", "mean"),
            bias_vs_expected_satt=("error_vs_expected_satt", "mean"),
            rmse_vs_expected_satt=("error_vs_expected_satt", lambda x: math.sqrt(float((x * x).mean()))),
            mean_max_abs_smd_before=("max_abs_smd_before", "mean"),
            mean_max_abs_smd_after=("max_abs_smd_after", "mean"),
            mean_treated_n=("treated_n", "mean"),
            mean_unique_controls_n=("unique_controls_n", "mean"),
            mean_max_control_reuse=("max_control_reuse", "mean"),
        )
    )
    summary["rmse_rank_within_setting"] = summary.groupby("setting")["rmse_vs_realized_satt"].rank(method="min")
    rmse_wide = summary.pivot(index="setting", columns="method", values="rmse_vs_realized_satt")
    comparison_rows = []
    for setting in range(1, 78):
        row = {"setting": setting}
        for method in sorted(expected_methods):
            row[f"rmse_{method}"] = float(rmse_wide.loc[setting, method])
        for baseline in BASELINES:
            if baseline not in rmse_wide.columns:
                continue
            for method in sorted(expected_methods - {baseline}):
                row[f"delta_rmse_{method}_minus_{baseline}"] = (
                    float(rmse_wide.loc[setting, method] - rmse_wide.loc[setting, baseline])
                )
        comparison_rows.append(row)
    comparisons = pd.DataFrame(comparison_rows)

    overall = (
        results.groupby("method", as_index=False)
        .agg(
            replications_n=("setting", "size"),
            pooled_replication_rmse=("error_vs_realized_satt", lambda x: math.sqrt(float((x * x).mean()))),
            mean_absolute_error=("absolute_error_vs_realized_satt", "mean"),
            signed_bias=("error_vs_realized_satt", "mean"),
            mean_max_abs_smd_after=("max_abs_smd_after", "mean"),
            mean_treated_n=("treated_n", "mean"),
        )
    )
    setting_rmse = summary.groupby("method").agg(
        mean_setting_rmse=("rmse_vs_realized_satt", "mean"),
        median_setting_rmse=("rmse_vs_realized_satt", "median"),
    ).reset_index()
    overall = overall.merge(setting_rmse, on="method", validate="one_to_one")
    for baseline in BASELINES:
        if baseline not in rmse_wide.columns:
            continue
        wins = {}
        for method in sorted(expected_methods - {baseline}):
            wins[method] = int((rmse_wide[method] < rmse_wide[baseline]).sum())
        overall[f"settings_beaten_vs_{baseline}"] = overall["method"].map(wins).fillna(0).astype(int)
        overall[f"fraction_settings_beaten_vs_{baseline}"] = overall[f"settings_beaten_vs_{baseline}"] / 77

    results.to_csv(root / "complete_information.csv", index=False)
    references.to_csv(root / "replication_reference.csv", index=False)
    summary.to_csv(root / "summary_by_setting.csv", index=False)
    comparisons.to_csv(root / "setting_rmse_comparisons.csv", index=False)
    overall.to_csv(root / "summary_overall.csv", index=False)
    if failure_parts:
        pd.concat(failure_parts, ignore_index=True).to_csv(root / "failures.csv", index=False)
    else:
        pd.DataFrame(columns=["setting", "replication", "error"]).to_csv(root / "failures.csv", index=False)

    source = setting_metadata[0]
    run_metadata = {
        "status": "complete", "settings_n": 77, "replications_per_setting": 100,
        "replications_total": 7700, "methods": sorted(expected_methods),
        "llm_weights_path_by_label": source["llm_weights_path_by_label"],
        "weight_sha256_by_label": source["weight_sha256_by_label"],
        "data_dir": source["data_dir"], "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "primary_metric": "Per-replication matched ATT error versus realized SATT; RMSE summarized within each setting and pooled across all replications.",
        "interpretation": "LLM vectors are fixed across all settings. Setting-wise wins describe transfer heterogeneity; they do not estimate setting-specific optimal weights.",
    }
    (root / "run_metadata.json").write_text(json.dumps(run_metadata, indent=2) + "\n", encoding="utf-8")
    print(f"Merged 77 settings and 7,700 replications into {root}")
    print("method | pooled RMSE | mean setting RMSE | wins vs identity / PS / PCA | mean max SMD")
    for _, row in overall.sort_values("pooled_replication_rmse").iterrows():
        print(
            f"{row['method']} | {row['pooled_replication_rmse']:.4f} | "
            f"{row['mean_setting_rmse']:.4f} | "
            f"{row.get('settings_beaten_vs_identity_generalized_mahalanobis', 0)}/77 / "
            f"{row.get('settings_beaten_vs_propensity_score_logit', 0)}/77 / "
            f"{row.get('settings_beaten_vs_pca_mahalanobis', 0)}/77 | "
            f"{row['mean_max_abs_smd_after']:.4f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
