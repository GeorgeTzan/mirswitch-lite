# docs/results/repeats/

Two more full sets of the experiments (`run2`, `run3`), made on 2026-12-13/14 with `lab/bench/run-all.sh` on the
same switch images as `docs/results/final/` (the first set). The report gives the range over all three sets; the
tables and figures in `docs/results/` come from the first set only. Partial runs were not rerun here. Raw packet
captures are not committed.

What moved between sets: E2 with several ports and E6 under load vary widely; E7 on vs is 20.6 or 29.4 points
depending on the spine the kernel picks; E4 on mir scored 0.714 in both sets because spine1 started without its
front-panel interfaces; E3/E8 build times vary by tens of seconds at 8 switches. E1 and E5 gave the same results.
