"""Evaluate fixed ACIC matching methods for one setting (intended for a job array)."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from load_acic_replication import DEFAULT_DATA_DIR, list_replications
from run_matching_experiment import read_named_ps_weights, run_replication_fixed_comparison


BASE_METHODS = {
    "identity_generalized_mahalanobis",
    "propensity_score_logit",
    "pca_mahalanobis",
    "identity_ps_augmented_generalized_mahalanobis",
    "pca_ps_augmented_mahalanobis",
}
EXPECTED_FILES = {
    "complete_information.csv", "replication_reference.csv", "feature_map.csv",
    "failures.csv", "progress.jsonl", "run_metadata.json",
}


def _completed(path: Path) -> set[str]:
    done = set()
    if not path.is_file():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            done.add(str(json.loads(line)["replication"]))
        except (ValueError, KeyError, TypeError):
            continue
    return done


def _append_rows(path: Path, rows: pd.DataFrame) -> None:
    rows.to_csv(path, mode="a", header=not path.exists() or path.stat().st_size == 0, index=False)


def _write_failures(path: Path, failures: dict[str, str]) -> None:
    pd.DataFrame(
        [{"setting": int(path.parent.name.split("_")[-1]), "replication": key, "error": value}
         for key, value in sorted(failures.items())],
        columns=["setting", "replication", "error"],
    ).to_csv(path.with_suffix(".csv.tmp"), index=False)
    path.with_suffix(".csv.tmp").replace(path)


def _method_names(labels: list[str]) -> set[str]:
    names = set(BASE_METHODS)
    for label in labels:
        safe = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower()
        names.add(f"llm_{safe}_generalized_mahalanobis")
        names.add(f"llm_{safe}_ps_augmented_generalized_mahalanobis")
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setting", type=int, required=True, choices=range(1, 78))
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--llm-weights", action="append", default=[], metavar="LABEL=JSON_PATH")
    args = parser.parse_args()
    try:
        weight_sets, weight_paths = read_named_ps_weights(args.llm_weights)
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        parser.error(str(exc))

    run_root = args.run_root.resolve()
    setting_dir = run_root / f"setting_{args.setting:02d}"
    if setting_dir.exists():
        unexpected = [item.name for item in setting_dir.iterdir() if item.name not in EXPECTED_FILES]
        if unexpected:
            raise ValueError(f"Unexpected files in {setting_dir}: {unexpected}")
    else:
        setting_dir.mkdir(parents=True)

    signatures = {
        label: hashlib.sha256(Path(path).read_bytes()).hexdigest()
        for label, path in weight_paths.items()
    }
    metadata_path = setting_dir / "run_metadata.json"
    if metadata_path.exists():
        old = json.loads(metadata_path.read_text(encoding="utf-8"))
        if old.get("weight_sha256_by_label") != signatures:
            raise ValueError("Saved setting results use different LLM weights; use a new run-root.")

    metadata = {
        "status": "running", "setting": args.setting,
        "expected_replications": 100, "data_dir": str(args.data_dir.resolve()),
        "run_root": str(run_root), "llm_weights_path_by_label": weight_paths,
        "weight_sha256_by_label": signatures,
        "methods": sorted(_method_names(list(weight_sets))),
        "target": "replication-specific realized SATT",
    }
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    results_path = setting_dir / "complete_information.csv"
    references_path = setting_dir / "replication_reference.csv"
    progress_path = setting_dir / "progress.jsonl"
    failures_path = setting_dir / "failures.csv"
    completed = _completed(progress_path)
    if results_path.exists():
        old = pd.read_csv(results_path)
        old = old.loc[old["replication"].astype(str).isin(completed)]
        old.to_csv(results_path, index=False)
    if references_path.exists():
        old = pd.read_csv(references_path)
        old = old.loc[old["replication"].astype(str).isin(completed)]
        old.to_csv(references_path, index=False)
    failures: dict[str, str] = {}
    if failures_path.exists():
        for _, row in pd.read_csv(failures_path).iterrows():
            if str(row["replication"]) not in completed:
                failures[str(row["replication"])] = str(row["error"])
    if not failures_path.exists():
        _write_failures(failures_path, failures)

    started = time.monotonic()
    replications = list_replications(args.setting, args.data_dir)
    for index, replication in enumerate(replications, start=1):
        if replication in completed:
            continue
        try:
            method_rows, references, feature_map = run_replication_fixed_comparison(
                args.setting, replication, args.data_dir, weight_sets
            )
            actual = set(method_rows["method"].astype(str))
            expected = _method_names(list(weight_sets))
            if actual != expected:
                raise RuntimeError(f"Unexpected methods: {sorted(actual ^ expected)}")
            if not (setting_dir / "feature_map.csv").exists():
                feature_map.to_csv(setting_dir / "feature_map.csv", index=False)
            _append_rows(results_path, method_rows)
            _append_rows(references_path, references)
            with progress_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps({"setting": args.setting, "replication": replication}) + "\n")
                stream.flush()
            completed.add(replication)
            failures.pop(replication, None)
            _write_failures(failures_path, failures)
        except Exception as exc:
            failures[replication] = repr(exc)
            _write_failures(failures_path, failures)
        if index % 10 == 0 or index == len(replications):
            print(
                f"Setting {args.setting}: scanned {index}/100; completed "
                f"{len(completed)}/100; failures {len(failures)}; "
                f"elapsed {time.monotonic() - started:.1f}s",
                flush=True,
            )

    metadata.update({
        "status": "complete" if len(completed) == 100 and not failures else "incomplete",
        "successful_replications": len(completed), "failure_rows": len(failures),
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": time.monotonic() - started,
    })
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"Setting {args.setting} status: {metadata['status']}; output: {setting_dir}", flush=True)
    return 0 if metadata["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
