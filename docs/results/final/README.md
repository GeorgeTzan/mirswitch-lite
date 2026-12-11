# docs/results/final/

The final runs. `lab/bench/run-all.sh` wrote one `<exp>/<platform>/<stamp>/` per run, `logs/` (one log per
run; `rerun-NN-...` for the one `--only` call made here, later calls add a stamp: `rerun-<stamp>-NN-...`) and
`run-all.json` (every run with its rc and status, and the `reruns` made afterwards). Raw packet captures (`raw/` under
a run) are not committed (`.gitignore`).

`docs/results/README.md` and `docs/results/figures/` are generated from this root (its first line,
`tables-root: docs/results/final`). The tables use the newest complete, full, non-error run per platform; the partial
runs that were rerun stay here and are listed in the README's `e2_runs` table and its "final runs" note.
