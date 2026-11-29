# CDC Natality 80/20 Weight Grid Search

This folder is a separate experiment on branch `cdc-natality-grid-search`. It
reads the existing cohort and PS-augmented LLM weights from `cdc natality/`;
it does not duplicate the raw or processed CDC data.

## Evaluation design

The cohort is randomly partitioned into an approximately 80% reference pool
and a 20% matching pool. The reference AIPW ATT is fit and estimated from the
reference pool only. A reproducible pilot sample (30,000 rows by default) is
drawn only from the matching pool and split by treatment and birth year into
60% train, 20% validation, and 20% test. Grid candidates are scored by their
absolute ATT gap from the fixed reference AIPW estimate. The validation gap
selects one winner for each start (identity and LLM). Test is loaded for
matching only after all shards complete.

The AIPW value is an estimated reference, not known causal truth. A pilot
test contains 6,000 rows; it is not the entire 20% matching pool. The full
80% is used for the AIPW reference, while `--pilot-rows` controls the size of
the matching search and pilot test sample. The grid has 12 fields and five
multipliers: 244,140,625 combinations per start, 488,281,250 weight vectors
across both starts.

Data defaults to
`../cdc natality/data/processed/pooled_2016_2024/analysis_cohort_singletons.csv`.
Weights default to the committed PS augmented JSON under
`../cdc natality/results/ps_augmented_matching/deepseek_api/`.

## SCC pilot

From the repository root, switch to this branch and pull it on SCC after
pushing the local branch. Then run from `cdc_natality_grid_search/`:

```bash
mkdir -p logs
qsub jobs/prepare.sge \
  --pilot-rows 30000 --seed 919 \
  --output-dir results/grid_80_20_pilot_20261129
```

The preparation job fits the AIPW reference on the 80% partition and stores the
shared train, validation, and untouched test pilot. After it finishes, verify
`manifest.json`, then time a small shard:

```bash
qsub -t 1-1 jobs/grid_shard.sge \
  --prepared-dir results/grid_80_20_pilot_20261129 \
  --prefix-dimensions 10
```

Shard 0 evaluates 25 multiplier combinations from each start. Choose a larger
array partition only after reviewing its runtime and memory use. The merge job
must wait until every shard for the chosen partition has completed:

```bash
qsub jobs/merge.sge \
  --prepared-dir results/grid_80_20_pilot_20261129 \
  --prefix-dimensions 6
```

The full 20% matching pool would contain millions of rows. Increasing
`--pilot-rows` also increases matching memory and runtime, so benchmark before
doing so. Run baseline comparators on the same held-out test sample if making a
direct method comparison under this new 80/20 protocol.
