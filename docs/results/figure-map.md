# Figure map: our figures and the paper's

Each row is one PNG in `docs/results/figures/<our figure>.png`, written by
`python -m mlab.exp.charts figures --root docs/results/final --out docs/results/figures` from the newest complete,
full, non-error run per platform under the root (the footer of each PNG names the run directories). "What the
paper shows" is quoted from the paper (`nsdi26-miao-whitebox.pdf`, NSDI '26 proceedings pages); none of it is
measured here.

| our figure | experiment | paper figure/table | what the paper shows | what we show |
|---|---|---|---|---|
| fig-e1-checklist | E1 | Table 2 (p. 1661; App. B Tables 5-7, p. 1667) | MirSwitch supports 89.5 % of 57 functionalities (p. 1660); SONiC-vs and SONiC-bmv2 lack warm reboot, platform-specific commands, CMIS, SFP utilities, drop counter and faithful ECMP | our 12-row checklist, each row measured pass / fail / not attempted per platform (vs, vpp, mir as run), next to the paper's three columns, quoted |
| fig-e2-pps | E2 | Fig. 8a/8b (p. 1661) | up to 3000 pps on a single port; 256 Kpps with 128 ports at 128 B, at least 2.2x SONiC-bmv2 and SONiC-vs | (a) received pps vs UDP payload, one flow across a 2x2 fabric; (b) aggregate pps vs ports (2-16) on one switch; vs / vpp / mir |
| fig-e3-scale | E3 | Fig. 9a/9b/9c (p. 1662) | CPU and memory grow linearly with the number of MirSwitch VMs (10-60); loss appears beyond 30 instances | per-switch CPU, whole-fabric host RAM and receiver loss vs switch count (4-12 containers), with the RAM/swap stop point labelled |
| fig-e8-construction | E8 | Fig. 10 (p. 1662) | construction time = link + node construction; DCN-S/M/L take 1.5 / 3.0 / 6.1 min | `mlab deploy` links_s + nodes_s vs switch count (same runs as E3) |
| fig-e4-ged | E4 | Fig. 12 (p. 1663; definition p. 1662) | MirSwitch similarity 100 %; SONiC-vs and SONiC-bmv2 "slightly lower" (splitting touches < 5 % of production) | 1 - normalised GED to `lab/topo/production-ref.yml`: shape only (paper-comparable) and with MAC/port/speed attributes |
| fig-e5-ecmp | E5 | Fig. 13 (p. 1663) | MirSwitch path consistency 100 %; SONiC-vs and SONiC-bmv2 below 65 % | % of 200 flows on the spine our written Alpha32 hash spec predicts, per platform, with the 50 % chance line |
| fig-e6-bfd | E6 | §2.2.1 BFD claim (p. 1655-1656) | BFD is not exercised unless the data plane forwards more than 10 pps; no detection-time number | BFD 100 ms x 3: state changes idle and under load (300 s each), detection and reroute time over 10 link-down trials |
| fig-e7-imbalance | E7 | Fig. 14 (p. 1663) | std. dev. of link utilisation vs production within 5 % for MirSwitch; 20 % SONiC-vs, 15 % SONiC-bmv2 (DCN-M) | std. dev. (pp) of measured minus predicted per-link share over 80 Zipf flows, with the simulated random-hash band; per-link shares |

`fig-components.png` (the component diagram in the write-up) is drawn by the same command; it is not a paper figure.
