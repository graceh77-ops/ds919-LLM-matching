"""Elicit named ACIC fixed-method weights, optionally including a PS coordinate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_ROOT = ROOT / "results" / "llm_weights" / "fixed_method_comparison"
FIELD_DICTIONARY = ROOT / "docs" / "llm_matching" / "field_dictionary.md"
API_URL = "https://api.deepseek.com/chat/completions"
SOURCE_KEYS = {f"x_{i}" for i in range(1, 59)}
ALL_KEYS = SOURCE_KEYS | {"PROPENSITY_SCORE"}
ASSESSMENT_KEYS = {
    "field", "likely_role", "confounding_priority_score", "treatment_relevance",
    "outcome_relevance", "temporal_or_causal_role", "evidence_basis",
    "confidence", "potential_adjustment_concern",
}
ALLOWED_ROLES = {
    "potential confounder", "treatment predictor only", "outcome predictor only",
    "mediator or post-treatment variable", "collider or possible collider", "unclear",
}
ALLOWED_EVIDENCE = {"established", "plausible", "speculative", "insufficient information"}
ALLOWED_CONFIDENCE = {"low", "medium", "high"}


def _prompt_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(r"(?ms)^---\s*\n(.*?)\n---\s*$", text)
    if not match:
        raise ValueError(f"Prompt delimiters are missing from {path}")
    return match.group(1).strip()


def _field_descriptions() -> str:
    descriptions = []
    for line in FIELD_DICTIONARY.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| `x_"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        field = cells[0].strip("`")
        descriptions.append(f"- `{field}` ({cells[2]}): {cells[3]}")
    if len(descriptions) != 58:
        raise ValueError(f"Expected 58 ACIC field descriptions; found {len(descriptions)}")
    return "\n".join(descriptions)


def _render_prompt(path: Path) -> str:
    return (
        _prompt_body(path)
        + "\n\n**ACIC source fields and descriptions:**\n\n"
        + _field_descriptions()
        + "\n\nReturn only the JSON object in the required schema."
    )


def _validate_direct_weights(content: str) -> dict[str, int]:
    values = json.loads(content)
    if not isinstance(values, dict) or set(values) != ALL_KEYS:
        raise ValueError("Response must contain x_1 through x_58 and PROPENSITY_SCORE only")
    if any(type(value) is not int or value < 0 or value > 10 for value in values.values()):
        raise ValueError("All weights must be integers from 0 through 10")
    if not any(values[field] for field in SOURCE_KEYS):
        raise ValueError("At least one source covariate must receive positive weight")
    return values


def _validate_causal(content: str) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, float]]:
    payload = json.loads(content)
    if not isinstance(payload, dict) or set(payload) != {"assessments", "propensity_score_coordinate"}:
        raise ValueError("Causal response must contain assessments and propensity_score_coordinate")
    rows = payload["assessments"]
    if not isinstance(rows, list) or len(rows) != 58:
        raise ValueError("Causal response must include exactly 58 source-field assessments")
    by_field = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != ASSESSMENT_KEYS:
            raise ValueError("Each source assessment must use the specified nine fields")
        field = row["field"]
        if field not in SOURCE_KEYS or field in by_field:
            raise ValueError(f"Unexpected or duplicate field: {field!r}")
        score = row["confounding_priority_score"]
        if type(score) is not int or not 0 <= score <= 4:
            raise ValueError(f"{field}: score must be an integer from 0 through 4")
        if row["likely_role"] not in ALLOWED_ROLES:
            raise ValueError(f"{field}: invalid likely_role")
        if row["evidence_basis"] not in ALLOWED_EVIDENCE or row["confidence"] not in ALLOWED_CONFIDENCE:
            raise ValueError(f"{field}: invalid evidence_basis or confidence")
        for key in ("treatment_relevance", "outcome_relevance", "temporal_or_causal_role", "potential_adjustment_concern"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise ValueError(f"{field}: {key} must be a nonempty string")
        by_field[field] = row
    if set(by_field) != SOURCE_KEYS:
        raise ValueError("Causal response is missing one or more source fields")
    ps = payload["propensity_score_coordinate"]
    ps_keys = {"matching_priority_score", "rationale", "evidence_basis", "confidence"}
    if not isinstance(ps, dict) or set(ps) != ps_keys:
        raise ValueError("Invalid propensity_score_coordinate assessment")
    ps_score = ps["matching_priority_score"]
    if type(ps_score) is not int or not 0 <= ps_score <= 4:
        raise ValueError("Propensity coordinate score must be an integer from 0 through 4")
    if ps["evidence_basis"] not in ALLOWED_EVIDENCE or ps["confidence"] not in ALLOWED_CONFIDENCE:
        raise ValueError("Invalid evidence_basis or confidence for propensity coordinate")
    if not isinstance(ps["rationale"], str) or not ps["rationale"].strip():
        raise ValueError("Propensity coordinate rationale must be nonempty")
    ordered = [by_field[f"x_{i}"] for i in range(1, 59)]
    weights = {row["field"]: row["confounding_priority_score"] * 2.5 for row in ordered}
    weights["PROPENSITY_SCORE"] = ps_score * 2.5
    if not any(weights[field] for field in SOURCE_KEYS):
        raise ValueError("At least one source covariate must receive positive weight")
    return ordered, ps, weights


def _request(api_key: str, model: str, prompt: str, timeout: int, max_tokens: int) -> dict[str, Any]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"DeepSeek API returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach DeepSeek API: {exc.reason}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, choices=("prior_judgment", "evidence_focused", "causal_assessment"))
    parser.add_argument("--prompt", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--model", default=os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"))
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        print("DEEPSEEK_API_KEY is not set in this terminal session.", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    prompt = _render_prompt(args.prompt)
    causal = args.name == "causal_assessment"
    run_time = datetime.now(timezone.utc)
    run_dir = args.output_root / args.name / run_time.strftime("%Y%m%dT%H%M%SZ")
    if run_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing run: {run_dir}")
    response = _request(api_key, args.model, prompt, args.timeout, 8192 if causal else 2048)
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0].get("message", {}).get("content"), str):
        raise ValueError("API response did not contain assistant text")
    raw = choices[0]["message"]["content"]
    run_dir.mkdir(parents=True)
    (run_dir / "prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    (run_dir / "api_response.json").write_text(json.dumps(response, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (run_dir / "raw_model_output.txt").write_text(raw + "\n", encoding="utf-8")
    if causal:
        assessments, ps_assessment, weights = _validate_causal(raw)
        (run_dir / "causal_assessments.json").write_text(
            json.dumps({"assessments": assessments, "propensity_score_coordinate": ps_assessment}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (run_dir / "weight_mapping.json").write_text(
            json.dumps({"rule": "0-to-4 priority score multiplied by 2.5", "weights": weights}, indent=2) + "\n",
            encoding="utf-8",
        )
    else:
        weights = _validate_direct_weights(raw)
    (run_dir / "weights.json").write_text(json.dumps(weights, indent=2) + "\n", encoding="utf-8")
    record = {
        "status": "success", "label": args.name, "schema": "causal-assessment-0-to-4-mapped-to-0-to-10" if causal else "59-direct-weights-0-to-10",
        "provider": "DeepSeek", "requested_model": args.model, "returned_model": response.get("model"),
        "prompt_path": str(args.prompt.resolve()),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "timestamp_utc": run_time.isoformat(), "temperature": 0, "thinking": "disabled",
        "response_format": "json_object", "usage": response.get("usage"),
    }
    (run_dir / "record.json").write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved weights and prompt record: {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
