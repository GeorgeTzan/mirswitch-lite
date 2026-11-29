#!/usr/bin/env bash
# Per-switch measurements. Run on the lab VM
# from the repo root as the normal user:
#
#   bash lab/bench/measure-switch.sh <vs|vpp> <out-dir> [topo.yml]
#
# Deploys the fabric (mlab destroys that topology first), measures, and leaves
# it deployed (destroy it yourself). Raw outputs go to <out-dir>:
#   timing.txt        deploy duration; seconds until h1 first pings h2
#   free-*.txt        `free -m` (before deploy, idle, under load)
#   stats-idle-N.txt  `docker stats --no-stream` x3, 20 s apart, after 60 s idle
#   stats-load-*.txt  `docker stats --no-stream` at t=12 s and t=22 s of iperf3
#   iperf3.json       `iperf3 -c h2 -t 30 -J` from h1 (single TCP stream)
#   spine-bytes.txt   per spine, rx+tx bytes on its eth* during the iperf3 run
#                     (shows which spine the flow hashed to)
#   memory-peak.txt   cgroup v2 memory.peak per switch (since container start)
#   summary.txt       the numbers above in one place
set -euo pipefail
P=$1; OUT=$2; TOPO=${3:-lab/topo/fabric.yml}
T=$(awk '/^name:/{print $2}' "$TOPO")
SW="$T-$P-spine1 $T-$P-spine2 $T-$P-leaf1 $T-$P-leaf2"
H1=$T-$P-h1; H2=$T-$P-h2
mkdir -p "$OUT"
stats() { docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' $SW; }
spine_bytes() { # name total-bytes over eth*
  for s in $T-$P-spine1 $T-$P-spine2; do
    echo "$s $(docker exec "$s" sh -c 'cat /sys/class/net/eth*/statistics/rx_bytes /sys/class/net/eth*/statistics/tx_bytes' | awk '{t+=$1} END {print t}')"
  done
}

free -m > "$OUT/free-before.txt"
t0=$(date +%s)
.venv/bin/python -m mlab deploy --topo "$TOPO" --platform "$P"
t1=$(date +%s)
until docker exec "$H1" ping -c1 -W1 192.168.12.10 >/dev/null 2>&1; do
  [ $(( $(date +%s) - t1 )) -lt 300 ] || { echo "no h1->h2 ping after 300 s" >&2; exit 1; }
  sleep 1
done
t2=$(date +%s)
printf 'deploy_s %d\nping_after_deploy_s %d\nping_after_start_s %d\n' \
  $((t1 - t0)) $((t2 - t1)) $((t2 - t0)) > "$OUT/timing.txt"

sleep 60
for i in 1 2 3; do
  stats > "$OUT/stats-idle-$i.txt"
  if [ $i -lt 3 ]; then sleep 20; fi
done
free -m > "$OUT/free-idle.txt"

spine_bytes > /tmp/spine-before.txt
docker exec -d "$H2" iperf3 -s -1
sleep 1
docker exec "$H1" iperf3 -c 192.168.12.10 -t 30 -J > "$OUT/iperf3.json" &
ip=$!
sleep 12; stats > "$OUT/stats-load-12s.txt"
sleep 10; stats > "$OUT/stats-load-22s.txt"
free -m > "$OUT/free-load.txt"
wait $ip
spine_bytes > /tmp/spine-after.txt
join /tmp/spine-before.txt /tmp/spine-after.txt \
  | awk '{printf "%s %d\n", $1, $3 - $2}' > "$OUT/spine-bytes.txt"

for c in $SW; do
  id=$(docker inspect -f '{{.Id}}' "$c")
  echo "$c $(( $(cat /sys/fs/cgroup/system.slice/docker-$id.scope/memory.peak) / 1048576 ))"
done > "$OUT/memory-peak.txt"

{
  echo "platform $P topo $T date $(date -u +%FT%TZ)"
  cat "$OUT/timing.txt"
  python3 - "$OUT/iperf3.json" <<'PY'
import json, sys
e = json.load(open(sys.argv[1]))["end"]
print("iperf3_recv_mbps %.0f retransmits %s" % (
    e["sum_received"]["bits_per_second"] / 1e6, e["sum_sent"].get("retransmits")))
PY
  echo "-- spine bytes during iperf3 (on-path spine carries ~2x the transfer)"; cat "$OUT/spine-bytes.txt"
  echo "-- memory.peak MiB"; cat "$OUT/memory-peak.txt"
  for f in "$OUT"/stats-idle-*.txt "$OUT"/stats-load-*.txt; do echo "-- $(basename "$f")"; cat "$f"; done
  for f in before idle load; do echo "-- free $f: $(sed -n 2p "$OUT/free-$f.txt")"; done
} > "$OUT/summary.txt"
cat "$OUT/summary.txt"
