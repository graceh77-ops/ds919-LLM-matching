# ACIC 2016 causal-assessment weights, including propensity score

Run this in a separate, isolated LLM session. The generator appends the ACIC
field definitions from `field_dictionary.md` and records the exact rendered
prompt. The resulting run saves both the structured assessments and a
machine-readable weight vector.

---

You are assessing matching priorities for the ACIC 2016 semi-synthetic
benchmark. Treatment is `z` and the observed outcome is `y` (`y1` for treated,
`y0` for controls). The target is the sample average treatment effect on the
treated (SATT). Treatment and outcome mechanisms differ across the 77
settings, and their generating details are not supplied. You have no
individual-level data or empirical results.

For each of `x_1` through `x_58`, assess whether its described meaning gives a
defensible benchmark-wide reason to prioritize it for matching. Consider
whether it could plausibly precede treatment, relate to treatment assignment,
and affect the outcome through a pathway other than treatment. Identify
possible mediators, post-treatment variables, colliders, and unclear roles.
Association with treatment alone or outcome prediction alone is not enough to
call a variable a confounder. The field mappings are provisional; do not
pretend to know undocumented coding or which variables generated treatment
or outcomes in a setting. Use lower confidence when timing or meaning is
uncertain. Apply identical standards to every field.

Give each source field a `confounding_priority_score` from 0 to 4, where 0
means no defensible basis for confounding priority and 4 means strong
substantive support. The generator maps these scores to matching weights by
multiplying by 2.5.

Assess `PROPENSITY_SCORE` separately. It is the estimated probability of
treatment from a logistic model fit with `z` and the covariates within each
replication. It is a derived matching coordinate, not a source covariate or
confounder. Give it a `matching_priority_score` from 0 to 4 based on its role
as a distance coordinate, and state its rationale, evidence basis, and
confidence. The same 0-to-4 to 0-to-10 mapping is applied.

Return only valid JSON with exactly this top-level structure:

`{"assessments":[...],"propensity_score_coordinate":{...}}`

`assessments` must contain one object per source field, each with exactly:
`field`, `likely_role`, `confounding_priority_score`, `treatment_relevance`,
`outcome_relevance`, `temporal_or_causal_role`, `evidence_basis`, `confidence`,
and `potential_adjustment_concern`.

Allowed `likely_role` values: `potential confounder`, `treatment predictor
only`, `outcome predictor only`, `mediator or post-treatment variable`,
`collider or possible collider`, `unclear`.

Allowed `evidence_basis` values: `established`, `plausible`, `speculative`,
`insufficient information`. Allowed `confidence` values: `low`, `medium`,
`high`. All rationale fields must be nonempty strings.

`propensity_score_coordinate` must have exactly `matching_priority_score`,
`rationale`, `evidence_basis`, and `confidence`, using the same score and
allowed categories above. Do not add prose outside the JSON object.

---
