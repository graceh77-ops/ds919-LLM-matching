"""Request outcome-blind covariate-priority weights from the DeepSeek API."""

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
PROMPT_PATH = (
    ROOT.parent
    / "docs"
    / "llm_matching"
    / "natality_weight extraction protocol"
    / "llm_prompt_covariate_weights.md"
)
OUTPUT_ROOT = ROOT / "results" / "matching results_2016-2024" / "deepseek_api"
API_URL = "https://api.deepseek.com/chat/completions"
NATALITY_KEYS = {
    "MAGER",
    "MRACEHISP",
    "MEDUC",
    "CIG0_R",
    "PRIORLIVE",
    "PRIORDEAD",
    "BMI_R",
    "RF_PDIAB",
    "RF_PHYPE",
    "SEX",
    "birth_year",
}
PS_AUGMENTED_KEYS = NATALITY_KEYS | {"PROPENSITY_SCORE"}
CAUSAL_ASSESSMENT_FIELDS = sorted(NATALITY_KEYS)
CAUSAL_ASSESSMENT_ROLES = {
    "potential confounder",
    "treatment predictor only",
    "outcome predictor only",
    "mediator or post-treatment variable",
    "collider or possible collider",
    "unclear",
}
CAUSAL_EVIDENCE_LEVELS = {
    "established",
    "plausible",
    "speculative",
    "insufficient information",
}
CAUSAL_CONFIDENCE_LEVELS = {"low", "medium", "high"}
CAUSAL_ASSESSMENT_KEYS = {
    "field",
    "likely_role",
    "confounding_priority_score",
    "treatment_relevance",
    "outcome_relevance",
    "temporal_or_causal_role",
    "evidence_basis",
    "confidence",
    "potential_adjustment_concern",
}
PROPENSITY_COORDINATE_KEYS = {
    "matching_priority_score",
    "rationale",
    "evidence_basis",
    "confidence",
}


def read_standalone_prompt(path: Path) -> str:
    """Return only the delimited prompt body, excluding its documentation wrapper."""
    text = path.read_text(encoding="utf-8")
    match = re.search(r"(?ms)^---\s*\n(.*?)\n---\s*$", text)
    if not match:
        raise ValueError(f"Could not find prompt delimiters in {path}")
    prompt = match.group(1).strip()
    if not prompt or "pilot" in prompt.lower() or "reference-error" in prompt.lower():
        raise ValueError("Prompt is empty or contains a prohibited evaluation-results term")
    return prompt


def validate_weights(content: str, expected_keys: set[str]) -> dict[str, int]:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Assistant response is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict) or set(parsed) != expected_keys:
        raise ValueError(
            f"Response must be an object with exactly the {len(expected_keys)} prespecified keys"
        )
    if any(type(value) is not int or not 0 <= value <= 10 for value in parsed.values()):
        raise ValueError("Every score must be an integer from 0 through 10")
    if not any(parsed.values()):
        raise ValueError("At least one score must be positive")
    return parsed


def validate_causal_assessments(
    content: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Assistant response is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict) or set(parsed) != {
        "assessments",
        "propensity_score_coordinate",
    }:
        raise ValueError(
            "Response must contain exactly assessments and propensity_score_coordinate"
        )
    assessments = parsed["assessments"]
    if not isinstance(assessments, list) or len(assessments) != len(CAUSAL_ASSESSMENT_FIELDS):
        raise ValueError("Response must contain exactly eleven covariate assessments")
    by_field: dict[str, dict[str, Any]] = {}
    for assessment in assessments:
        if not isinstance(assessment, dict) or set(assessment) != CAUSAL_ASSESSMENT_KEYS:
            raise ValueError("Each assessment must contain exactly the nine specified fields")
        field = assessment["field"]
        if not isinstance(field, str) or field not in CAUSAL_ASSESSMENT_FIELDS or field in by_field:
            raise ValueError(f"Unexpected or duplicate covariate field: {field!r}")
        score = assessment["confounding_priority_score"]
        if type(score) is not int or not 0 <= score <= 4:
            raise ValueError(f"{field}: confounding_priority_score must be an integer from 0 to 4")
        if not isinstance(assessment["likely_role"], str) or assessment["likely_role"] not in CAUSAL_ASSESSMENT_ROLES:
            raise ValueError(f"{field}: invalid likely_role")
        if not isinstance(assessment["evidence_basis"], str) or assessment["evidence_basis"] not in CAUSAL_EVIDENCE_LEVELS:
            raise ValueError(f"{field}: invalid evidence_basis")
        if not isinstance(assessment["confidence"], str) or assessment["confidence"] not in CAUSAL_CONFIDENCE_LEVELS:
            raise ValueError(f"{field}: invalid confidence")
        for key in (
            "treatment_relevance",
            "outcome_relevance",
            "temporal_or_causal_role",
            "potential_adjustment_concern",
        ):
            if not isinstance(assessment[key], str) or not assessment[key].strip():
                raise ValueError(f"{field}: {key} must be a nonempty string")
        by_field[field] = assessment
    missing = set(CAUSAL_ASSESSMENT_FIELDS) - set(by_field)
    if missing:
        raise ValueError(f"Missing covariate assessments: {', '.join(sorted(missing))}")
    propensity = parsed["propensity_score_coordinate"]
    if not isinstance(propensity, dict) or set(propensity) != PROPENSITY_COORDINATE_KEYS:
        raise ValueError("propensity_score_coordinate must contain exactly the four specified fields")
    score = propensity["matching_priority_score"]
    if type(score) is not int or not 0 <= score <= 4:
        raise ValueError(
            "Propensity-coordinate matching_priority_score must be an integer from 0 to 4"
        )
    if not isinstance(propensity["rationale"], str) or not propensity["rationale"].strip():
        raise ValueError("Propensity-coordinate rationale must be a nonempty string")
    if (
        not isinstance(propensity["evidence_basis"], str)
        or propensity["evidence_basis"] not in CAUSAL_EVIDENCE_LEVELS
    ):
        raise ValueError("Propensity-coordinate evidence_basis is invalid")
    if (
        not isinstance(propensity["confidence"], str)
        or propensity["confidence"] not in CAUSAL_CONFIDENCE_LEVELS
    ):
        raise ValueError("Propensity-coordinate confidence is invalid")
    return [by_field[field] for field in CAUSAL_ASSESSMENT_FIELDS], propensity


def request_completion(
    api_key: str, prompt: str, model: str, timeout: int, max_tokens: int = 512
) -> dict[str, Any]:
    request_body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    request = urllib.request.Request(
        API_URL,
        data=json.dumps(request_body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"DeepSeek API returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach DeepSeek API: {exc.reason}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prompt",
        type=Path,
        default=PROMPT_PATH,
        help="Standalone delimited prompt file (defaults to the original Natality prompt).",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=OUTPUT_ROOT,
        help="Directory for a timestamped elicitation record.",
    )
    parser.add_argument(
        "--schema",
        choices=("natality", "ps-augmented", "ps-residual", "causal-assessment"),
        default="natality",
        help=(
            "Expected JSON keys; select ps-augmented for the 12-score propensity-"
            "augmented comparator prompt (ps-residual remains a compatible alias); "
            "causal-assessment expects structured 0-to-4 covariate assessments."
        ),
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"),
        help="DeepSeek model name (default: DEEPSEEK_MODEL or deepseek-flash)",
    )
    parser.add_argument("--timeout", type=int, default=120, help="API timeout in seconds")
    args = parser.parse_args()

    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        print(
            "DEEPSEEK_API_KEY is not set. Set it in this terminal session, then rerun.",
            file=sys.stderr,
        )
        return 2
    if args.timeout <= 0:
        parser.error("--timeout must be a positive number")

    try:
        prompt = read_standalone_prompt(args.prompt)
        max_tokens = 4096 if args.schema == "causal-assessment" else 512
        response = request_completion(
            api_key, prompt, args.model, args.timeout, max_tokens=max_tokens
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    timestamp = datetime.now(timezone.utc)
    run_dir = args.output_root / timestamp.strftime("%Y%m%dT%H%M%SZ")
    if run_dir.exists():
        print(f"Output directory already exists; refusing to overwrite: {run_dir}", file=sys.stderr)
        return 1
    run_dir.mkdir(parents=True)

    (run_dir / "api_response.json").write_text(
        json.dumps(response, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0].get("message", {}).get("content"), str):
        print(f"Saved API response, but it did not contain assistant text: {run_dir}", file=sys.stderr)
        return 1

    content = choices[0]["message"]["content"]
    (run_dir / "raw_model_output.txt").write_text(content + "\n", encoding="utf-8")
    try:
        if args.schema == "causal-assessment":
            assessments, propensity_assessment = validate_causal_assessments(content)
            # Convert the 0-to-4 assessment score linearly to the established
            # 0-to-10 weight scale. The derived propensity coordinate is
            # assessed separately as a matching coordinate, not a confounder.
            weights = {
                item["field"]: item["confounding_priority_score"] * 2.5
                for item in assessments
            }
            weights["PROPENSITY_SCORE"] = (
                propensity_assessment["matching_priority_score"] * 2.5
            )
            expected_keys = PS_AUGMENTED_KEYS
            if not any(weights.values()):
                raise ValueError("All covariate and propensity-coordinate scores are zero")
        else:
            expected_keys = (
                PS_AUGMENTED_KEYS
                if args.schema in {"ps-augmented", "ps-residual"}
                else NATALITY_KEYS
            )
            weights = validate_weights(content, expected_keys)
    except ValueError as exc:
        print(f"Saved raw response, but weight validation failed: {exc}\n{run_dir}", file=sys.stderr)
        return 1

    if args.schema == "causal-assessment":
        (run_dir / "causal_assessments.json").write_text(
            json.dumps(
                {
                    "assessments": assessments,
                    "propensity_score_coordinate": propensity_assessment,
                },
                indent=2,
                ensure_ascii=False,
            ) + "\n",
            encoding="utf-8",
        )
    (run_dir / "weights.json").write_text(
        json.dumps(weights, indent=2) + "\n", encoding="utf-8"
    )
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    validation_note = (
        "- Validation: passed; exactly eleven covariate assessments with integer "
        "confounding-priority scores from 0 to 4, plus an LLM-assessed propensity-coordinate "
        "score from 0 to 4.\n"
        "- Weight mapping: assessment score multiplied by 2.5 for the 0-to-10 covariate "
        "and propensity-coordinate scales.\n"
        if args.schema == "causal-assessment"
        else f"- Validation: passed; exactly {len(expected_keys)} required integer scores from 0 to 10.\n"
    )
    causal_record_section = (
        "## Validated causal assessments\n\n"
        f"```json\n{json.dumps({'assessments': assessments, 'propensity_score_coordinate': propensity_assessment}, indent=2, ensure_ascii=False)}\n```\n\n"
        if args.schema == "causal-assessment"
        else ""
    )
    record_text = "".join([
        "# DeepSeek API weight elicitation record\n\n"
        f"- Requested at (UTC): {timestamp.isoformat()}\n"
        f"- Prompt source: `{args.prompt.resolve()}`\n"
        f"- Provider: DeepSeek API\n"
        f"- Requested model: `{args.model}`\n"
        f"- Weight schema: `{args.schema}` ({len(expected_keys)} fields)\n"
        f"- Returned model: `{response.get('model', 'not reported')}`\n"
        f"- API response ID: `{response.get('id', 'not reported')}`\n"
        f"- API endpoint: `{API_URL}`\n"
        "- Thinking mode: disabled\n"
        "- Temperature: 0\n"
        f"- Maximum output tokens: {max_tokens}\n"
        "- Response format: JSON object\n"
        f"- Prompt SHA-256: `{prompt_hash}`\n"
        f"- Finish reason: `{choices[0].get('finish_reason', 'not reported')}`\n"
        f"- Token usage: `{json.dumps(response.get('usage', 'not reported'))}`\n",
        validation_note,
        "- Retries or manual edits: none; this script sends one request.\n\n"
        "## Exact prompt sent\n\n"
        f"```text\n{prompt}\n```\n\n",
        causal_record_section,
        "## Validated weights\n\n"
        f"```json\n{json.dumps(weights, indent=2)}\n```\n"
    ])
    (run_dir / "record.md").write_text(
        record_text,
        encoding="utf-8",
    )
    print(f"Validated DeepSeek weights and saved run record to: {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
