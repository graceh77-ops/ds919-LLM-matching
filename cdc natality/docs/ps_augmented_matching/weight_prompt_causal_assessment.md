# Causal-assessment prompt for propensity-score-augmented CDC Natality matching

This prompt elicits structured, evidence-aware assessments of the eleven source
covariates. The extraction script saves those assessments separately and maps
their 0-to-4 confounding-priority scores to the existing 0-to-10 matching-score
scale. It separately asks the LLM to assess `PROPENSITY_SCORE` as a matching
coordinate, not as a source covariate or confounder, and maps that score to its
weight as well.

Use the script with `--schema causal-assessment`. The resulting run folder will
contain both `causal_assessments.json` and a compatible `weights.json`.

---

You are assisting with the design of an observational study using CDC Natality
data from 2016 through 2024.

**Research question**

Estimate the effect of maternal smoking during pregnancy on infant birthweight
among the study population. Treatment is maternal smoking during pregnancy
(`CIG_REC = Y`); the comparison group is births with `CIG_REC = N`. The outcome
is infant birthweight in grams (`DBWT`). The goal is to identify pre-treatment
covariates that merit higher priority when matching treated and untreated
births.

**Your task**

For each source covariate below, assess its potential causal role in this
specific study. Consider:

1. Whether it is plausibly determined before or independently of treatment.
2. Whether it could plausibly influence maternal smoking or be associated with
   treatment assignment.
3. Whether it could plausibly influence birthweight through a pathway that
   does not run through maternal smoking.
4. Whether it may instead be a mediator, collider, consequence of treatment, or
   have an unclear role.
5. How strong and applicable the evidence is to this population and these field
   definitions. Distinguish established evidence from plausible but uncertain
   reasoning.

A high confounding-priority score requires a defensible basis for considering
the field a pre-treatment common cause of treatment and outcome. Association
with treatment alone or outcome alone is insufficient. Predictive importance is
not the same as confounding importance. Use the same scoring standard for every
field; scores need not sum to a fixed total.

**Limits**

You are not given individual-level treatment or outcome observations or
estimated associations. Do not claim to know the empirical strength of a
field's relationship with maternal smoking or birthweight in this cohort. Do
not infer causal effects from association alone, invent citations or facts, or
assume causal roles not supported by the description. If timing, coding, or
causal role is ambiguous, state what is missing, lower confidence, and avoid
overstating the score.

**Fields**

- `MAGER`: Mother's age in years; a pre-pregnancy characteristic.
- `MRACEHISP`: Mother's race and Hispanic-origin recode; a social-context
  measure that may relate to exposure and outcome through structural and social
  factors, not a biological cause.
- `MEDUC`: Mother's education; generally established before pregnancy.
- `CIG0_R`: Mother's cigarette-use category before pregnancy; prior smoking
  behavior.
- `PRIORLIVE`: Number of the mother's previous live births now living; prior
  pregnancy history.
- `PRIORDEAD`: Number of the mother's previous live births now dead; prior
  pregnancy history.
- `BMI_R`: Mother's recoded pre-pregnancy body mass index category; a baseline
  health characteristic.
- `RF_PDIAB`: Whether the mother had pre-pregnancy diabetes; a baseline health
  characteristic.
- `RF_PHYPE`: Whether the mother had pre-pregnancy hypertension; a baseline
  health characteristic.
- `SEX`: Infant sex; may strongly predict birthweight but is not an established
  cause of maternal smoking during pregnancy.
- `birth_year`: Calendar year of birth, 2016 through 2024; may capture changes
  in population composition, policy, and measurement over time.

**Output**

Return one valid JSON object with exactly two keys, `assessments` and
`propensity_score_coordinate`. `assessments` must be an array containing
exactly one assessment for each of the eleven fields above.
Each assessment must contain exactly these keys:

- `field`: the exact field name
- `likely_role`: one of `potential confounder`, `treatment predictor only`,
  `outcome predictor only`, `mediator or post-treatment variable`,
  `collider or possible collider`, or `unclear`
- `confounding_priority_score`: integer from 0 to 4; 0 means no defensible
  basis for prioritizing the field as a confounder and 4 means strong
  substantive support
- `treatment_relevance`: concise assessment, including uncertainty
- `outcome_relevance`: concise assessment, including uncertainty
- `temporal_or_causal_role`: concise assessment of timing and possible causal
  role
- `evidence_basis`: one of `established`, `plausible`, `speculative`, or
  `insufficient information`
- `confidence`: one of `low`, `medium`, or `high`
- `potential_adjustment_concern`: concise concern, or `none identified`

Keep each rationale concise (one or two sentences). Do not include a matching
weight vector, prose outside the JSON object, markdown fences, citations, or
additional keys. `PROPENSITY_SCORE` is a derived matching coordinate, not a
source covariate; assess its potential role as a matching coordinate in a
separate section, not as a confounder. Do not claim to know the estimated
score's empirical quality or whether the propensity model is correctly
specified.

For the propensity-score coordinate, assess its general methodological
justification and possible limitations in this matching representation. A
propensity score can summarize measured treatment predictors and may support
balance when appropriately estimated, but it is derived from the listed
covariates, adds no new source information, and may be redundant with them.
Without observed data or model diagnostics, do not claim it improves balance
or matching here. Assign a separate `matching_priority_score` from 0 to 4,
where 0 means little general justification for giving this coordinate extra
distance influence and 4 means strong general methodological justification.
Give a concise rationale, evidence basis, and confidence using the same limits
on speculation.

The JSON object must have exactly two top-level keys: `assessments` and
`propensity_score_coordinate`. The latter must contain exactly
`matching_priority_score`, `rationale`, `evidence_basis`, and `confidence`.
`rationale` must be a concise nonempty string; use the same allowed
evidence-basis and confidence categories specified above.
The script maps this score to the `PROPENSITY_SCORE` weight using the same
linear 0-to-4 to 0-to-10 mapping used for source covariates.

---
