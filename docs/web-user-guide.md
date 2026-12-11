# MirSwitch-lite web app: user guide

For a team member who has never opened the app. For installing it, the reverse proxy, the audit
log and the security model, see `docs/web.md` (the operator guide). Everything here follows the code in `mirweb/` (the routes and the JS of each room); where
behaviour depends on timing or setup that we have not measured, the text says so.

## 1. What it is

MirSwitch-lite is a **software model of whitebox switches**. There is no real hardware
anywhere: every "switch" is an emulated SONiC container running on one lab VM. The app is the
lab's control room: it shows the live network, lets you break it, and compares what a model
predicts with what the switches' own counters measured.

- **The network:** four switches, `spine1`, `spine2`, `leaf1`, `leaf2`, and two hosts, `h1`
  (behind leaf1) and `h2` (behind leaf2). Each leaf has a cable to each spine. (Other topology
  files exist, e.g. `e1`, `vlan`, `production-ref`, but the Oracle, Chassis and X-ray rooms use
  the four-switch fabric.)
- **Three platforms**, i.e. three different ways to emulate the switch:
  - `vs`: SONiC with the plain virtual switch (grey in the UI).
  - `vpp`: SONiC on VPP (blue).
  - `mir`: SONiC on VPP plus the MirSwitch semantic adaptor and a hardware model (orange). Only
    mir has "hardware": an EEPROM, fans, PSUs and optics, so the Chassis and X-ray rooms are
    mir only.
- **Which fabric on which platform** (from the topology files and `mirweb/lab.py`): `fabric-mir`
  runs only on mir; `fabric`, `fabric-b` and `e1` run on vs or vpp. The Oracle compares
  `fabric-mir` on mir against `fabric-b` on vs (it falls back to `fabric` on vs).
- **Real data only.** Nothing in the UI is pre-scripted. Dots follow measured packet rates, fan
  blades follow the speed SONiC reports. If there is no data the thing stands still and says
  why ("lab not running", "not deployed", "mir only").

It is built for a desktop or projector (readable at 1280x720); there is no mobile layout.

## 2. Getting an account

There is no sign-up page. **An admin creates your account on the lab VM:**

```sh
cd ~/mirswitch-lite
.venv/bin/python -m mirweb adduser <name>      # prompts twice for the password
```

- The password is typed by the person who will use it, at that prompt (at least 12
  characters). Nobody else types it, and it is never written down in the repo, in chat or in a
  script. Do not send passwords to anyone, including an assistant.
- Names are 1-32 characters from `a-z 0-9 _ -`.
- To change a password, run `adduser` again with the same name (your open sessions end). The
  admin can also run `users` (list) and `deluser <name>`.
- Treat an account as operator access to the lab: you can deploy, destroy and break things.

## 3. Logging in

Open the URL the team serves the app at. The sign-in page asks for **User** and **Password**.

- Sessions last 8 hours and end whenever the service restarts. If a request comes back
  "login required" the page sends you to the sign-in page.
- After 5 wrong tries for the same user from the same address, the same user 20 times, or 30
  from one address (each within 10 minutes) you get "too many failed logins". Behind the current
  forwarder every browser looks like the same address, so one person's 30 wrong passwords can
  lock everybody out for up to 10 minutes (see `docs/web.md`).
- **Log out** is the button at the top right.

## 4. The screen

- **Left rail:** the five rooms (Fabric, Oracle, Chassis, X-ray, Lab) and a `>_` button for the
  console drawer.
- **Top bar:** the **lab pill** (what is deployed, e.g. `fabric-mir on mir 4/4`, or "lab not
  running"), a **fabric selector** (one button per deployed fabric, to choose which one the Fabric
  room and the console look at), the **Ctrl+K** button, your user name and Log out.
- **Bottom ticker:** the latest events (link changes, cuts, SAI calls, jobs, console commands),
  newest first.
- **Toasts** pop up for refusals and results.

## 5. Lab room: deploy, reset, experiments

Start here. **Until you deploy something the Fabric room shows a dim blueprint and the pill says
"lab not running".** Nothing moves and there are no cables to cut.

**Launch panel.** One tile per allowed (topology, platform) pair. Pick one, then:
- **Deploy** brings it up (and turns on port-counter polling, which the Fabric room needs for
  its rates).
- **Reset** destroys it and deploys it again.
- If the deploy would replace something already up with the same lab name, the button asks for a
  second click ("confirm deploy") and says what it replaces. mlab tears down every platform of
  the same lab name, so e.g. `fabric` on vs and `fabric-mir` on mir (both lab name `fab`)
  replace each other, while `fabric-b` (`fbb`) can run next to `fabric-mir`.
- A **RAM bar** shows memory available against mlab's estimate for the pick.
- The **job log** below shows the job's real output while it runs. Only one lab job at a time.

**Oracle pair.** A panel for the two fabrics the Oracle needs: `fabric-mir` on mir and
`fabric-b` on vs. Select one, deploy it, then the other; "Open the Oracle" appears when both
are up.

**Experiment cards** (one per experiment in the catalogue: e1, e2_pps, e3_scale, e4_ged, e5,
e6_bfd, e7, pmon_load, vpp_txoff). Each card shows the experiment, the **paper figure or table**
it corresponds to, a strip of **beads** for its committed runs (platform colour; hollow = quick
run; red ring = failed), the selected run's figure (drawn by the server from that run's
`summary.json`) or its numbers, and a **raw data (.tar.gz)** download.

To run one: choose the platform on the card and press **Run (quick)** or **Run (full)** (full asks
for a second click and warns it can take long; a full E3 takes hours).

- An experiment **deploys its own fabric**, so the lab must be **completely empty**: no mlab
  container at all, including stopped ones left by an interrupted run. If it is not, the panel
  says why and offers **Clear the lab** (two clicks; destroys every mlab container).
- **Quick E5** is the fastest useful demo run: pick the E5 card ("ECMP path consistency",
  paper Fig. 13), choose a platform, press Run (quick), watch the live log, and when it ends the
  new hollow bead and its Fig. 13 appear on the card. The card shows the expected time.
- While an experiment runs the lab is locked for everyone (see section 12).

## 6. Fabric room: the live map

The topology as a living map of the deployed fabric (use the selector if several are up).

- **Particles** stream along every cable, one stream per direction. How many per second
  leave each end is proportional to that direction's **measured packets per second** (from the
  switches' port counters, polled about every 2 s). The legend states the scale ("1 dot = N
  packets"), the same for all links; speed is constant, so only density carries data. No
  counters or first read means no dots, and the legend says so. Port LEDs on each switch follow
  the link's oper state.
- **Hover (or click) a cable** for its card: oper state, rate each way in packets/s and bit/s, a
  60 s sparkline, and buttons (cut cable / splice, and a console button for each end).
- **Click a switch** to open its console in the drawer (hosts only show a hint: the console
  reaches switches only).
- **Cut a cable:** swipe across a **switch-to-switch** cable (host cables cannot be cut), or use
  the card's **cut cable** button, or the palette. This really runs
  `config interface shutdown <port>` on the switch. The map waits for the measured port change
  before the cable "snaps", so the break is real, not drawn.
- **The measured timeline.** A stopwatch panel opens at the top right and stamps each event as
  the server polls it (port oper state, BGP and, where the topology has BFD, BFD, on both ends,
  about every 100 ms) on a log time axis from 1 ms to 20 s, with the command and its return code.
  It watches a 15 s window. Each time is when a poll saw the change, so it can be one sample
  period late (the footer says so). The panel's x closes it.
- **Splice it back:** click the gap between the broken ends, or the card's splice button
  (`config interface startup`). It is timed the same way.
- If the cut was made from another browser, splice still works from the link's own first end:
  other cases are untested.

## 7. Oracle room: prediction versus measurement

The paper's Fig. 13 as a game: *does the emulated leaf put a flow on the spine the real
hardware would pick?*

1. **Build a flow:** h1 to h2, UDP, with source and destination port sliders (or **Roll** for random
   ports). A column per platform, **mir** and **vs**, shows the fabric it uses; a column whose
   fabric is not deployed is veiled "not deployed" with a button to the Lab room (the other
   column still works; at least one must be up).
2. **Send this flow** (or **Fire 20**, a volley of 20 flows from E5's generator with a random
   seed).
3. For each flow the **hardware model's prediction** arrives first and is drawn as a dashed
   **ghost** path. Then the real packets go and the uplink of leaf1 whose TX counter rose lights
   up (one dot per 10 packets actually counted), with a **check** (matches the prediction) or a
   **cross** stamp, or **?** when the packets could not be attributed to one uplink.
4. The **scoreboard** per platform counts only measured, attributed flows (at least 150 of the
   200 packets on one uplink); unattributed ones are listed but not scored. "reset score" clears
   it. The score and flow table live in this browser tab's session storage, not on the server.

The info line under each column names the next hops and the hash model used ("model: ... hash").
Requires the Fabric to carry traffic, so it needs a deployed lab; it takes the flows lock while
packets are sent.

## 8. Chassis room (mir only)

A mir switch drawn as hardware: pick a switch by its tab (default spine1).

- **Front panel:** the platform's port cages with an LED per port following the link's oper
  state; cabled ports show the peer. The label shows the EEPROM data (product, P/N, S/N, MAC, platform).
- **Rear panel:** **fan trays** whose blades turn at the speed % SONiC itself reports
  (`show platform fan`), and **PSUs** (`show platform psustatus`).
- **Inject a failure:** drag a fan tray or PSU down (or focus it and press Enter) to set its status to
  `fail`. This is an injected failure, not a removal: SONiC still says "Present". Drag it up (or
  Enter) to clear it. (The hardware-model state is changed; SONiC's own tools then report it.)
- **Optic:** click a port, then drag the **optic RX power** slider (-40 to +5 dBm) or tick
  **flicker** (square wave between -30 dBm and the slider, 2 s period). Ports with no optic in
  hw-state say so (mlab fits optics only to ports in use).
- **Breakout:** choose a mode and **Try it**. If the platform offers that mode, a second click
  is needed because SONiC really re-splits the port and the cable on it stops working.
  Otherwise SONiC's refusal is shown.
- **Beside it, refreshed every 2 s:** `show platform fan`, `psustatus`, the transceiver DOM, and
  the last 20 syslog lines of thermalctld, psud, xcvrd and mirsw, so you see the switch's own
  reaction. New or changed lines are highlighted.

If no mir fabric is deployed the room says "mir only: no mir fabric is deployed" with a button
to deploy `fabric-mir` in the Lab.

## 9. X-ray room (mir only)

The inside of a mir switch as four layers: **SONiC (orchagent, syncd), SAI, semantic adaptor,
VPP.**

- **Layer stack:** each new SAI call in the adaptor's log drops a pulse down the layers it
  reached. A call with no VPP operation stops at the adaptor; one the adaptor refused
  (TableFull, MissingDependency...) stops there in red. Only calls that happen while you
  watch are animated; the backlog is listed, not animated. Click a log row to trace its prefix.
- **SAI to VPP log:** newest calls first, with status and the VPP operations they became.
- **Fig. 6 trace (the paper's layout):** the adaptor's snapshot as three columns, **prefix
  table, next-hop table and groups, VPP FIB.** Click a prefix (default `192.168.12.0/24`) and
  lines connect it to its next-hop group and members, and to its real VPP FIB entry (read with
  `vppctl show ip fib`, buckets and raw output available).
- **TCAM gauge:** routes used out of capacity (the capacity is read from the switch's
  `/etc/mirswitch/semantic.json`).
- **Provoke SAI calls:** the **Shut / Start** buttons run
  `config interface shutdown|startup <port>` on one of that switch's uplinks, through the
  restricted console. BGP withdraws and relearns the routes, so you see the adaptor rewrite the ECMP
  groups. **Press Start again when done.**
- Tabs choose the switch (default leaf1).

## 10. Console drawer

Open it with the `>_` rail button, the handle at the bottom, the backtick key, by clicking a switch
or a cable card's "console" button, or from the palette. One **tab per switch**; the prompt shows the
switch name.

It is **not a shell.** Only an allowlist of SONiC commands works: `show ...` topics (ip route,
ip bgp summary, interfaces status/counters/transceiver, version, lldp, platform, ...),
`ping`, `traceroute`, `vtysh -c show ...`, a few `config interface | route | vlan` forms,
`sfputil show`, `psuutil`, `decode-syseeprom`, and (mir, vpp) a fixed set of `vppctl show ...`.
Lines are at most 200 characters, use only letters, digits, space and `. _ : / , = -`, and no
absolute paths or `..`. The server checks every line; a rejected line says why (charset, path,
not an allowed command, rate, busy, locked). Output is cut at 256 KiB and each command times out
after 30 s.

- **Tab** completes from the allowlist (port names for `config interface ...`), **Up/Down**
  walk the history, **Esc** closes the drawer.
- Typing `leaf1: show ip route` in the palette runs it directly.
- `config ...` commands (including the X-ray Shut/Start and Chassis breakout buttons) are
  **refused while a lab job, a cable cut or an Oracle volley is running**; `show` still works.

## 11. Ctrl+K palette and keyboard

- **Ctrl+K** (or Cmd+K) opens or closes the **palette**; the header button does the same.
  Type to filter: *Go to* each room, *Open* a switch's console, *Cut* or *Splice* each
  switch-to-switch link, or type `switch: command` (e.g. `leaf1: show ip route`) to run a
  console command. Up/Down choose, Enter runs, Esc closes. Switch and link entries appear only when
  a fabric is deployed.
- **`** (backtick) toggles the console drawer (not while typing in an input).
- **Esc** closes the palette, the drawer or a pinned cable card.
- Switches, cables, splice points, ports, and fan/PSU trays can be focused with Tab and
  activated with Enter or Space.
- If your system asks for reduced motion, animation stops and every value stays readable.
- No other shortcuts are defined in the code.

## 12. Limits and locks

- **One lab at a time.** Deploy, reset, clear and experiments are one lab job at a time; a
  second start answers busy and the Lab room shows the running job's log.
- **Locks between jobs.** Lab jobs, cable cuts and Oracle volleys lock each other out
  (the message says which kind holds the lock). While any runs, hardware changes (Chassis fan,
  PSU, optic) and console `config ...` commands are refused; `show` commands and all reads still
  work. A hardware change or console config itself takes no lock.
- **Cable cuts:** one at a time (each holds its 15 s measurement window); no rate limit.
- **Rate limits per user:** console 30 lines/min (one command in flight, 3 tabs); Oracle
  runs 10/min; hardware changes 30/min; experiments 3/hour and one at a time; raw-data downloads
  6/min and one at a time; at most 4 cable-cut timeline sockets.
- **Experiments need an empty lab** and lock it for everyone until they end.
- **Labs unusable while a bench run is running.** A bench run is `lab/bench/run-all.sh`, which
  reruns every experiment on vs, vpp and mir and runs `mlab destroy --all` after each. It
  works on the VM outside the web app. The web app has no code that knows about it (no mention
  of it in `mirweb/`), so what you will see is the lab filling with its containers and being
  wiped between runs: deploys can clash with it, experiments get "lab not clean", and your
  fabric can vanish under you. Whether the web service itself refuses actions during a bench
  run is untested. Rule of thumb: do not use the web app while a bench run is active, and ask
  whoever started it.
- Everything you do is written to an audit log with your name.

## 13. A 5-minute demo script

Prepare before the audience arrives: logged in, 1280x720 or larger on the projector, and
`fabric-mir` on mir **deployed** (and `fabric-b` on vs if you want the two-column Oracle). Check
that the pill says `fab on mir 4/4` style text and no bench run or experiment is running. Deploy
takes a while (the Lab shows its time); how long depends on the topology.

| Time | Do | Say |
|---|---|---|
| 0:00 | Fabric room | "No hardware: emulated SONiC switches. Every dot is measured packet rate from the switches' counters, one dot = N packets as the legend says." Hover a cable for rates and the sparkline. |
| 0:45 | Swipe across a leaf-spine cable | "That ran `config interface shutdown` on the real switch. The cable only snaps when the port change is measured." Point at the stopwatch: port, BGP (and BFD) stamps, each within one poll period. |
| 1:30 | Click the splice gap | "Same in reverse." Wait for the stamps; close the timeline. |
| 2:00 | Oracle room, press Fire 20 | "The hardware model guesses the spine first (dashed ghost). Then packets go and leaf1's uplink counter shows where they really went. Scoreboard: how often the emulated switch agrees." Mention the "?" flows are not scored. |
| 3:00 | Chassis room, drag a fan tray down | "mir has hardware: fans, PSU, optics." The fan reading and the syslog box change on their own, because SONiC reports the failure. Drag it back up. Optionally slide the optic RX power down. |
| 4:00 | X-ray room, press Shut on an uplink, then Start | "The paper's Fig. 6: SONiC calls SAI, the semantic adaptor turns it into VPP operations." Watch pulses drop through the layers, click a prefix to trace it to the VPP FIB. |
| 4:40 | Ctrl+K, type `leaf1: show ip route` | "A restricted console, an allowlist and no shell, because the switch containers are privileged." |
| 5:00 | Lab room, E5 card | Mention quick E5 and its Fig. 13 as the same Oracle test in bulk; do not start it live unless the lab is empty (it needs an empty lab and cannot run next to your deployed fabric). |

If something fails live, the ticker and toasts say why; section 14 covers the usual causes. The
demo's screenshots, for a fallback slide, are in `docs/results/ui-screenshots/` (e.g.
`1280-fabric-live-traffic.jpg`, `1280-cut-measured-timeline.jpg`,
`1280-oracle-20-flows-mir-vs-scoreboard.jpg`, `1280-chassis-fan-psu-pulled.jpg`,
`1280-xray-fig6-ecmp-trace.jpg`, `1280-console-drawer.jpg`, `1280-command-palette.jpg`).

## 14. Troubleshooting

| Symptom | Likely cause and what to do |
|---|---|
| Sign-in says "wrong user name or password" | Wrong credentials, or the account does not exist yet: ask an admin to run `adduser`. |
| "too many failed logins" (429) | Login limits (section 3). Wait up to 10 minutes. |
| "busy; try again in a moment" (503) at login | Too many password checks at once; retry. |
| Back at the sign-in page unexpectedly | Session expired (8 h), service restarted, or your password was changed. |
| Pill says "lab not running"; Fabric shows a dim blueprint | Nothing deployed. Lab room, pick a pair, Deploy. |
| Pill says "lab status unreadable" or "lab down (...)" | The server could not read docker/mlab state. Ask the admin; see `journalctl -u mirswitch-web`. |
| Fabric: legend says "port counters not polled... no dots" | The fabric was not deployed through the Lab room's Deploy (which turns on counter polling). Reset it from the Lab room. |
| "busy: a lab job ... is running" | One of the locks in section 12. Wait for it to end, or follow its log in the Lab. |
| Experiment buttons greyed out, "Experiments need an empty lab" | A fabric is up or containers are left over. Use **Clear the lab** (this destroys everything deployed). |
| "lab not clean" after pressing Run | Same, or a bench run is using the lab. |
| Oracle column veiled "not deployed" | That fabric is not up (`fabric-mir` on mir or `fabric-b` on vs). |
| Oracle flows show "?" | Packets could not be attributed to one uplink; not scored. |
| Chassis or X-ray says "mir only" | No mir fabric is deployed; vs and vpp have no hardware or adaptor. |
| A console line is "rejected (...)" | Read the reason: charset, path, not on the allowlist, rate, busy, or locked. |
| Cut says "no port change measured within 15 s" | The command ran but the switch's port did not change in the window; the map follows the next poll. |
| Cable timeline drops mid-run | The app falls back to reading the whole timeline over HTTP. If it never connects, a proxy may not be passing WebSockets (the operator's job, `docs/web.md`). |
| Everything refused with 403 | The page was loaded from an address that is not the configured public origin; use the address the team gave you. |
| Anything weird | Reload the page; the lab keeps running (state is on the server, not in your browser). Oracle scores and some selections are per browser tab. |
