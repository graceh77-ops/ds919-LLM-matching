# ACIC 2016 prior-judgment weights, including propensity score

Run this in an isolated LLM session. The generator appends the ACIC field
definitions from `field_dictionary.md` and records the exact rendered prompt.

---

Assign relative matching-priority weights from 0 to 10 for the ACIC 2016
benchmark. The simulation mechanisms vary across settings and are not provided.
Use only the treatment/outcome definitions and the appended field descriptions.
Do not use individual-level data, simulation results, previous weight vectors,
or assumptions about which fields generated treatment or outcomes.

Treatment is `z`, a binary assignment. The observed outcome is `y`, equal to
`y1` for treated units and `y0` for controls. The benchmark's primary target is
the sample average treatment effect on the treated (SATT). Assign weights as
broad prior judgments for use across the benchmark, not as claims that a field
is a confounder in every setting. A high outcome-prediction value alone does
not establish confounding priority.

The 58 ACIC fields are de-identified CPP variables. Their labels are
provisional; the source package does not provide a complete field-by-field
crosswalk. Treat uncertain meanings cautiously. Categorical codes have no
provided substantive category labels.

Also score `PROPENSITY_SCORE`, a matching coordinate defined as the estimated
probability of treatment from a logistic model fit using `z` and the 58
covariates separately within each replication. It is a derived score, not a
source field or a known confounder. Give it a relative matching-priority
weight for use when it is appended to the covariate representation.

Use the same scale consistently. Zero means no priority; 10 means highest
relative priority. Scores need not sum to a fixed total. Do not force every
field to receive a positive score.

Return only one JSON object with exactly the keys `x_1` through `x_58` plus
`PROPENSITY_SCORE`, each with an integer from 0 to 10. Do not include prose,
citations, markdown fences, or additional keys.

---
