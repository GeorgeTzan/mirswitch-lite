"""Experiments. Each module exposes run(platform, topo_path, quick, **kw) -> Path (the run dir);
kw carries optional per-experiment options (e.g. poll_sleep_usec, only for VPP-based platforms
and only when the user gave --vpp-poll-sleep).

REGISTRY is a plain dict literal; a task that adds an experiment imports its module
here and adds one entry, e.g. {"e2_pps": e2_pps}.

Platform rule: an experiment never compares platform names. It deploys with
common.deploy / common.runtime_for, resolves poll-sleep with common.poll_sleep_for and records
it with common.platform_fields (poll_sleep_usec for every VPP-based platform, nothing otherwise).
Shared helpers (host_ip, wait_ping, start_server, save_iperf3, parse_udp, median, wait_bgp)
live in common; experiments do not import private names from each other.

Entry points: `python -m mlab exp <name> ...` and `python -m mlab.exp <name> ...` (same
arguments; --out DIR sets the results root, passed to run() as results_root). Every run()
first calls common.require_clean_lab(): it refuses to start while any mlab-labelled container
exists (`mlab status` lists them, `mlab destroy --all` removes them).

Run-outcome contract. summary.json is written last, through
common.write_summary(run_dir, summary, status=..., quick=...), and always carries:
- "complete": true (the file exists only for a finished run; an interrupted run has none);
- "status": "ok"      every planned measurement was made (a sweep that stopped at its
                      RAM/swap guard after measuring is ok; so is a measured negative
                      outcome such as vpp_txoff's result "tcp_not_carried"),
            "partial" the run finished but some measurements failed (recorded as {"error"}
                      entries next to the good ones),
            "error"   nothing usable was measured; "error" says why;
- "quick": bool.
Domain-specific outcomes go in their own keys (E3 per-size "status", vpp_txoff "result"),
never in the top-level status. Charts (common.load_runs) skip quick runs and status "error"
runs; a summary without "status" predates the contract and reads as "ok". "supersedes" is
written only by full, non-error runs and names a full, non-error run of the same series.
"""
from __future__ import annotations

from types import ModuleType

from mlab.exp import e2_pps, e3_scale, e4_ged, e6_bfd, vpp_txoff
from mirswitch.exp import e1_features, e5_paths, e7_util, pmon_load  # noqa: E402 - these experiments live in mirswitch.exp

REGISTRY: dict[str, ModuleType] = {"e1": e1_features, "e2_pps": e2_pps, "e3_scale": e3_scale, "e4_ged": e4_ged,
                                   "e5": e5_paths, "e6_bfd": e6_bfd, "e7": e7_util, "pmon_load": pmon_load,
                                   "vpp_txoff": vpp_txoff}
