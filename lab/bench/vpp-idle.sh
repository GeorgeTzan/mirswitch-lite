#!/usr/bin/env bash
# VPP poll-sleep-usec vs idle CPU and throughput
# Run on the lab VM from the repo root:
#
#   bash lab/bench/vpp-idle.sh [value ...]     (default: unset 10 100 1000)
#
# For each value: deploys lab/topo/fabric.yml on vpp (replacing any fabric of that
# name), waits for h1 -> h2 ping and then 60 s, takes 3 docker stats samples of the
# four switches, runs 3 x 30 s TCP and 3 x 30 s UDP 128 B iperf3 h1 -> h2. Raw data:
# docs/results/vpp-idle/trials3/<value>/ (3 TCP + 3 UDP trials; never overwrites). Destroys the fabric on exit, also on failure.
set -euo pipefail
cd "$(dirname "$0")/../.."
trap '.venv/bin/python -m mlab destroy --topo lab/topo/fabric.yml --platform vpp' EXIT
values=("$@")
[ ${#values[@]} -gt 0 ] || values=(unset 10 100 1000)
for v in "${values[@]}"; do
  echo "== poll-sleep-usec: $v" >&2
  .venv/bin/python -m mlab.exp.vpp_idle "$v"
done
