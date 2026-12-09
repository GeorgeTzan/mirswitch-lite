"""The restricted switch console: an allowlist of SONiC commands, never a shell.

The switch containers run privileged, so a shell in one reaches the VM. A line is checked
in this order, and the first rule it breaks is named in the rejection:
  length   at most 200 characters
  charset  only A-Z a-z 0-9 space . _ : / , = -  (so no ; | & $ ` < > \\ ' " newline tab or
           non-ASCII lookalike)
  path     no token, nor a piece of one after `=` or `,`, is `..`, has a `..` component or
           starts with `/` (and commands run with
           working directory /tmp, so a relative path cannot name a system file either)
  command  the tokens match one of the forms below (shlex-split, posix)
Allowed forms:
  show <topic> ...   topic in SHOW_TOPICS; `show platform <x>` x in PLATFORM_TOPICS;
                     no -f/--follow anywhere
  ping <ip> [-c N], 1 <= N <= 10             (-c 4 when not given, so it ends)
  traceroute <ip>
  vtysh -c show ...                          the words after -c become one argv element
                                             (FRR matches the whole line as one command)
  config interface shutdown|startup EthernetN   (every config form: refused while a lab job,
                                                 a cable cut or a volley holds its lock)
  config interface breakout EthernetN <mode> -y -f
  config route add|del prefix <cidr> nexthop <ip>
  config vlan add|del <id>;  config vlan member add|del <id> EthernetN   (id 1..4094)
  sfputil show ... (no -f/--follow);  psuutil version|numpsus|status [-i N];  decode-syseeprom
  vppctl show <one of VPP_FORMS>             mir and vpp only. A fixed table, because the VPP
                                             CLI runs the rest of a line as further commands
                                             when a show command stops parsing early.
run() executes the argv with `docker exec -w /tmp <container> timeout -k 2 30 ...` (an argv
list), stops it after 30 s and stops reading (and kills the client) past 256 KiB per stream.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import subprocess
import threading

import anyio
import anyio.to_thread
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from mirweb import audit
from mirweb.auth import ws_user
from mirweb.limits import Bucket, Slots
from mlab import _sh, cli
from mlab.topo import Topology

MAX_LINE = 200
MAX_MESSAGE = 4096
OUTPUT_CAP = 256 * 1024
TIMEOUT_S = 30
WORKDIR = "/tmp"
RATE = (30, 60)  # console lines per user per minute
SOCKETS_PER_USER = 3
IN_FLIGHT_PER_USER = 1
IN_FLIGHT_TOTAL = 4  # console commands running at once, all users (own thread limiter)
VPP_PLATFORMS = ("mir", "vpp")
SHOW_TOPICS = frozenset({
    "interfaces", "ip", "ipv6", "vlan", "version", "platform", "lldp", "arp", "ndp", "mac",
    "runningconfiguration", "system-memory", "processes", "uptime"})
# `show platform <x>`: no `firmware` (it runs `sudo fwutil show <free args>`, which can untar
# and mount)
PLATFORM_TOPICS = frozenset({"summary", "syseeprom", "psustatus", "fan", "temperature", "voltage",
                             "current", "pcieinfo", "ssdhealth"})
FOLLOW = frozenset({"-f", "--follow"})
_PIECES = re.compile(r"[=,]")
PSUUTIL = (["version"], ["numpsus"], ["status"])
_CHARSET = re.compile(r"[A-Za-z0-9 ._:/,=-]*")
_ETH = re.compile(r"Ethernet(0|[1-9][0-9]{0,3})")
_MODE = re.compile(r"[1-9][0-9]?x[1-9][0-9]{0,2}G")
_NUM = re.compile(r"(0|[1-9][0-9]{0,4})")
# a VPP interface name: starts with a letter and holds a digit (host-eth1, local0, loop0,
# Ethernet0, GigabitEthernet0/8/0), so it cannot be a bare VPP command word
_VPP_IF = re.compile(r"(?=[A-Za-z0-9._/-]*[0-9])[A-Za-z][A-Za-z0-9._/-]{0,63}")


class Rejected(ValueError):
    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


class NotFound(LookupError):
    """Not a switch of this topology (hosts are not reachable from the console)."""


def _ip(tok: str) -> bool:
    try:
        ipaddress.ip_address(tok)
        return True
    except ValueError:
        return False


def _cidr(tok: str, version: int | None = None) -> bool:
    if "/" not in tok:
        return False
    try:
        net = ipaddress.ip_network(tok, strict=False)
    except ValueError:
        return False
    return version is None or net.version == version


def _vlan(tok: str) -> bool:
    return bool(_NUM.fullmatch(tok)) and 1 <= int(tok) <= 4094


def _vpp_form(rest: list[str]) -> bool:
    """`vppctl show <rest>`: one of the fixed forms, nothing more."""
    fixed = (["version"], ["version", "verbose"], ["int", "addr"], ["interface", "address"],
             ["errors"], ["runtime"], ["trace"], ["acl-plugin", "acl"], ["bfd", "sessions"])
    if rest in [list(f) for f in fixed]:
        return True
    if rest[:1] in (["interface"], ["int"], ["hardware-interfaces"], ["hardware"]):
        return len(rest) == 1 or (len(rest) == 2 and bool(_VPP_IF.fullmatch(rest[1])))
    for words, version in ((["ip", "fib"], 4), (["ip6", "fib"], 6)):
        if rest[:2] == words:
            return len(rest) == 2 or (len(rest) == 3 and _cidr(rest[2], version))
    return False


def _command(t: list[str], platform: str | None) -> list[str] | None:
    """The argv for an allowed token list, else None."""
    n = len(t)
    if n == 0:
        return None
    head = t[0]
    if head == "show":
        if n >= 3 and t[1] == "platform" and t[2] not in PLATFORM_TOPICS:
            return None
        return t if n >= 2 and t[1] in SHOW_TOPICS and not FOLLOW & set(t) else None
    if head == "ping" and n in (2, 4) and _ip(t[1]):
        if n == 2:
            return [*t, "-c", "4"]
        if t[2] == "-c" and _NUM.fullmatch(t[3]) and 1 <= int(t[3]) <= 10:
            return t
        return None
    if head == "traceroute" and n == 2 and _ip(t[1]):
        return t
    if head == "vtysh" and n >= 3 and t[1] == "-c" and t[2] == "show":
        return ["vtysh", "-c", " ".join(t[2:])]
    if head == "config" and n >= 2:
        sub = t[1:]
        if (len(sub) == 3 and sub[0] == "interface" and sub[1] in ("shutdown", "startup")
                and _ETH.fullmatch(sub[2])):
            return t
        if (len(sub) == 6 and sub[:2] == ["interface", "breakout"] and _ETH.fullmatch(sub[2])
                and _MODE.fullmatch(sub[3]) and sub[4:] == ["-y", "-f"]):
            return t
        if (len(sub) == 6 and sub[0] == "route" and sub[1] in ("add", "del")
                and sub[2] == "prefix" and _cidr(sub[3]) and sub[4] == "nexthop" and _ip(sub[5])):
            return t
        if len(sub) == 3 and sub[0] == "vlan" and sub[1] in ("add", "del") and _vlan(sub[2]):
            return t
        if (len(sub) == 5 and sub[:2] == ["vlan", "member"] and sub[2] in ("add", "del")
                and _vlan(sub[3]) and _ETH.fullmatch(sub[4])):
            return t
        return None
    if head == "sfputil" and n >= 2 and t[1] == "show" and not FOLLOW & set(t):
        return t
    if head == "psuutil":
        rest = t[1:]
        if rest in [list(f) for f in PSUUTIL]:
            return t
        if len(rest) == 3 and rest[:2] == ["status", "-i"] and _NUM.fullmatch(rest[2]) and 1 <= int(rest[2]) <= 16:
            return t
        return None
    if head == "decode-syseeprom" and n == 1:
        return t
    if (head == "vppctl" and n >= 3 and t[1] == "show" and platform in (None, *VPP_PLATFORMS)
            and _vpp_form(t[2:])):
        return t
    return None


def parse(line: str, platform: str | None = None) -> list[str]:
    """The argv for an allowed console line; Rejected(rule) otherwise. With `platform`,
    platform-specific commands (vppctl) are checked too."""
    if not isinstance(line, str) or len(line) > MAX_LINE:
        raise Rejected("length")
    if not _CHARSET.fullmatch(line):
        raise Rejected("charset")
    try:
        tokens = shlex.split(line, posix=True)
    except ValueError:  # unreachable: no quotes or backslashes pass the charset
        raise Rejected("charset") from None
    for tok in tokens:  # the token, and each piece after an `=` or `,` in it (--opt=/abs)
        for piece in _PIECES.split(tok):
            if piece.startswith("/") or ".." in piece.split("/"):
                raise Rejected("path")
    argv = _command(tokens, platform)
    if argv is None:
        raise Rejected("command")
    return argv


def _exec(cmd: list[str], timeout: float) -> tuple[int, str, str, bool, bool]:
    """(rc, stdout, stderr, truncated, timed_out). Each stream is read up to OUTPUT_CAP; past
    that the process is killed instead of being read into memory (tests patch this)."""
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    bufs = [bytearray(), bytearray()]
    over = threading.Event()

    def pump(stream, buf):
        fd = stream.fileno()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return
            room = OUTPUT_CAP - len(buf)
            buf += chunk[:max(0, room)]
            if len(chunk) > room and not over.is_set():
                over.set()
                p.kill()

    pumps = [threading.Thread(target=pump, args=(s, b), daemon=True)
             for s, b in ((p.stdout, bufs[0]), (p.stderr, bufs[1]))]
    for t in pumps:
        t.start()
    timed_out = False
    try:
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        rc, timed_out = p.wait(), True
    for t in pumps:
        t.join(timeout=5)
    for s in (p.stdout, p.stderr):
        s.close()
    out, err = (b.decode("utf-8", errors="replace") for b in bufs)
    return rc, out, err, over.is_set(), timed_out


def run(topo: Topology, platform: str, switch: str, argv: list[str],
        timeout: int = TIMEOUT_S) -> dict:
    """Run an allowed argv (from parse) in the switch's container: {rc, stdout, stderr,
    truncated}. rc -9 with "timed out after N s" when it ran too long."""
    if switch not in {s.name for s in topo.switches}:
        raise NotFound(f"no switch {switch!r} in topology {topo.name}")
    cmd = _sh.priv(["docker", "exec", "-w", WORKDIR, cli.cname(topo, platform, switch),
                    "timeout", "-k", "2", str(timeout), *argv])
    rc, out, err, truncated, timed_out = _exec(cmd, timeout + 5)
    if truncated:
        return {"rc": rc, "stdout": out, "stderr": err + f"\n(output cut at {OUTPUT_CAP // 1024} KiB; "
                "the command was stopped)", "truncated": True}
    if timed_out or rc in (124, 137):  # our wait, or `timeout` in the container (TERM, KILL)
        return {"rc": -9, "stdout": out, "stderr": f"timed out after {timeout} s", "truncated": False}
    return {"rc": rc, "stdout": out, "stderr": err, "truncated": False}


def holder(locks) -> tuple[str, str] | None:
    """(owner, lock name) of the first held lock, else None."""
    for lock in locks:
        owner = lock.owner if lock is not None else None
        if owner is not None:
            return owner, lock.name
    return None


def router(lab, locks=()) -> APIRouter:
    """locks: the lab, fault and flows locks. While one is held (a deploy/reset/clear or an
    experiment, a cable-cut window, an Oracle volley) a `config ...` line is refused
    ({"rejected": "locked", "busy": owner, "kind": lock name}): it would change the fabric
    under that job's measurement. Show commands stay allowed."""
    r = APIRouter()
    bucket = Bucket(*RATE)
    sockets, in_flight = Slots(SOCKETS_PER_USER), Slots(IN_FLIGHT_PER_USER)
    limiter: list = []  # created on first use, inside the event loop

    @r.websocket("/ws/console/{topo}/{platform}/{switch}")
    async def console_ws(ws: WebSocket, topo: str, platform: str, switch: str):
        user = ws_user(ws)
        ip = ws.client.host if ws.client else None
        await ws.accept()
        where = {"topo": topo, "platform": platform, "switch": switch}

        async def refuse(code: int, error: str) -> None:
            audit.write(user, ip, "console open", where, code)
            await ws.send_json({"error": error, "code": code})
            await ws.close(code=4000 + code)

        if user is None:
            return await refuse(401, "login required")
        try:
            t = lab.checked(topo, platform)
            if switch not in lab.switch_names(topo):
                raise HTTPException(404, f"{switch!r} is not a switch of {topo}; "
                                         f"the console reaches switches only")
        except HTTPException as e:
            return await refuse(e.status_code, e.detail)
        if not sockets.acquire(user):
            return await refuse(429, f"at most {SOCKETS_PER_USER} console tabs per user")
        if not limiter:
            limiter.append(anyio.CapacityLimiter(IN_FLIGHT_TOTAL))
        audit.write(user, ip, "console open", where, "ok")
        try:
            while True:
                text = await ws.receive_text()
                if ws_user(ws) is None:  # logged out, expired or password changed meanwhile
                    audit.write(user, ip, "console", where, "rejected: login")
                    await ws.send_json({"error": "login required", "code": 401})
                    await ws.close(code=4401)
                    return
                try:
                    msg = json.loads(text) if len(text) <= MAX_MESSAGE else None
                except ValueError:
                    msg = None
                line = msg.get("line") if isinstance(msg, dict) else None
                if not isinstance(line, str):
                    await ws.send_json({"rejected": "format"})
                    continue
                args = {**where, "line": line[:MAX_LINE]}
                if not bucket.take(user):
                    audit.write(user, ip, "console", args, "rejected: rate")
                    await ws.send_json({"rejected": "rate"})
                    continue
                try:
                    argv = parse(line, platform)
                except Rejected as e:
                    audit.write(user, ip, "console", args, f"rejected: {e.rule}")
                    await ws.send_json({"rejected": e.rule})
                    continue
                held = holder(locks) if argv[0] == "config" else None
                if held is not None:
                    audit.write(user, ip, "console", args, f"rejected: locked by {held[1]} {held[0]}")
                    await ws.send_json({"rejected": "locked", "busy": held[0], "kind": held[1]})
                    continue
                if limiter[0].available_tokens < 1 or not in_flight.acquire(user):
                    audit.write(user, ip, "console", args, "rejected: busy")
                    await ws.send_json({"rejected": "busy"})
                    continue
                try:
                    args = {**where, "argv": argv}
                    audit.write(user, ip, "console", args, "exec")  # before: fail closed
                    await ws.send_json({"argv": argv})
                    try:
                        out = await anyio.to_thread.run_sync(run, t, platform, switch, argv,
                                                             limiter=limiter[0])
                    except Exception as e:
                        why = " ".join(str(e).split())[:300] or type(e).__name__
                        audit.write(user, ip, "console", args, f"error: {why}")
                        await ws.send_json({"error": why})
                        continue
                    audit.write(user, ip, "console", args, out["rc"])
                    await ws.send_json(out)
                finally:
                    in_flight.release(user)
        except WebSocketDisconnect:
            return
        finally:
            sockets.release(user)
            audit.write(user, ip, "console close", where, "ok")

    return r
