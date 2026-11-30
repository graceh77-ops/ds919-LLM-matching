# CDC Natality coarse grid search

This experiment uses one shared AIPW reference estimated on approximately 95%
of the pooled 2016–2024 singleton cohort. The remaining approximately 5% is
assigned to five disjoint matching groups of approximately 1% each. Every
group is split 60/20/20 by treatment and birth year. Candidates are selected
by mean absolute ATT gap from the shared AIPW reference across all five
validation groups; selected weights are evaluated on all five untouched test
groups. The AIPW value is an estimated reference, not known causal truth.

The coarse search uses multipliers `0.1, 1, 10` on the eleven fields and the
propensity score: 3^12 = 531,441 combinations per start, or 1,062,882 weight
vectors across identity and LLM starts. The five groups are aggregated for
each candidate; they are not five separate exhaustive searches.

## SCC commands

Run from `cdc_natality_grid_search/`. Use a new output directory for this
design; do not reuse the earlier 80/20 pilot directory.

```bash
mkdir -p logs
qsub jobs/prepare.sge \
  --seed 919 \
  --multipliers 0.1 1 10 \
  --output-dir results/grid_95_5_five_1pct_20261130
```

After preparation completes, time one small shard:

```bash
qsub -t 1-1 jobs/grid_shard.sge \
  --prepared-dir results/grid_95_5_five_1pct_20261130 \
  --prefix-dimensions 10
```

If the shard completes and its runtime is acceptable, submit the full array.
With three multiplier levels and seven prefix dimensions, there are 2,187
shards, each covering 243 multiplier combinations evaluated from both starts:

```bash
qsub -t 1-2187 -tc 5 jobs/grid_shard.sge \
  --prepared-dir results/grid_95_5_five_1pct_20261130 \
  --prefix-dimensions 7 \
  --batch-size 8 --checkpoint-every 1
```

Each shard has a 24-hour wall-time limit and checkpoints after every batch.
If tasks are interrupted, resubmit the full array with `--resume`; completed
shards exit without rerunning and incomplete shards continue from their last
checkpoint:

```bash
qsub -t 1-2187 -tc 5 jobs/grid_shard.sge \
  --prepared-dir results/grid_95_5_five_1pct_20261130 \
  --prefix-dimensions 7 \
  --batch-size 8 --checkpoint-every 1 --resume
```

After all 2,187 tasks finish, merge and evaluate the selected weights on the
five held-out test groups:

```bash
qsub jobs/merge.sge \
  --prepared-dir results/grid_95_5_five_1pct_20261130 \
  --prefix-dimensions 7
```

Results include each fold's test metrics in `test_results_by_fold.csv` and
their aggregate in `test_summary.csv`. The preparation job creates the AIPW
reference and matching samples anew so the reference is disjoint from all five
matching groups.
