# ACIC 2016 evidence-focused weights, including propensity score

Run this in a separate, isolated LLM session. The generator appends the ACIC
field definitions from `field_dictionary.md` and records the exact rendered
prompt.

---

Assign matching-priority weights from 0 to 10 for the ACIC 2016 benchmark.
Prioritize established evidence or a strong substantive rationale. Avoid
speculation, and do not infer empirical relationships from the ACIC data.

Treatment is `z`, a binary assignment. The observed outcome is `y`, equal to
`y1` for treated units and `y0` for controls. Treatment and outcome mechanisms
vary across simulation settings and are not disclosed. The primary target is
the sample average treatment effect on the treated (SATT). The weights are one
benchmark-wide prior, not setting-specific causal findings.

The 58 fields are de-identified CPP variables. The supplied labels are
provisional because there is no complete field-by-field crosswalk. Do not
invent field meanings, code labels, citations, or causal roles. If the
description is uncertain, use a conservative score. Predictive importance for
the outcome alone is not sufficient evidence of confounding importance.

Also assign a weight to `PROPENSITY_SCORE`, the estimated probability of
treatment from a logistic model fit using `z` and the 58 covariates separately
within each replication. It is a derived matching coordinate, not a source
covariate. Score its utility as a distance coordinate; do not call it a
confounder or infer that it is correctly specified.

Apply the same evidence standard and score direction to all entries. Zero
means no defensible priority; 10 means strongest relative priority. Scores
need not sum to a fixed total.

Return only one JSON object with exactly the keys `x_1` through `x_58` plus
`PROPENSITY_SCORE`, each an integer from 0 to 10. No prose, citations,
markdown fences, or extra keys.

---
