# MirSwitch-lite web app: operator guide

The web app (`mirweb/`) is the lab's control room: the live fabric, a restricted switch
console, cable cuts with a measured timeline, the Oracle (ECMP prediction vs measured path),
the mir chassis (fan/PSU/optic failure injection), the SAI-to-VPP X-ray and the experiments.
It runs on the lab VM as user `lab` and listens on **127.0.0.1:8080 only**. Making it
reachable (TLS, a host name, the firewall) is the team's job, through a reverse proxy; this
repo documents what that proxy must do but does not configure it.

## Install (on the lab VM)

The code lives in `~/mirswitch-lite` (the post-receive checkout of `git push vm main`), the
Python environment in `~/mirswitch-lite/.venv`:

```sh
cd ~/mirswitch-lite
.venv/bin/pip install -r requirements-web.txt        # fastapi, uvicorn, websockets
sudo install -d -o lab -g root -m 0755 /etc/mirswitch-web /var/log/mirswitch-web
# optional: the exact origin users load the app from (strongly recommended, see below);
# add --trust-proxy-headers only behind nginx/Caddy set up as below, never behind socat
echo 'MIRWEB_ARGS=--public-origin https://lab.example.org' | sudo tee /etc/mirswitch-web/web.env
sudo install -m 0644 lab/web/mirswitch-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mirswitch-web
systemctl status mirswitch-web            # journalctl -u mirswitch-web for its log
```

A fresh install has **no accounts**: nobody can log in until the team adds one.

### Accounts (`adduser`)

Each person creates their own account and types their own password; nobody else (and no
script, and no AI assistant) ever types or stores it:

```sh
cd ~/mirswitch-lite
.venv/bin/python -m mirweb adduser <name>    # prompts twice (getpass); at least 12 characters
.venv/bin/python -m mirweb users             # list the names
.venv/bin/python -m mirweb deluser <name>    # remove one account; the others are kept
```

Names are 1-32 of `a-z 0-9 _ -`. The users file is `/etc/mirswitch-web/users.json` (mode
0600, owner lab, outside the repo; scrypt n=2^14 r=8 p=1, 16-byte salt). Changes apply
without a restart.

**Rotating a password:** run `adduser <name>` again with the same name. It replaces the hash;
every session of that user ends at its next request (each session carries a fingerprint of
the hash). `deluser` ends the removed user's sessions the same way. A service restart logs
everybody out (sessions live in memory; they last 8 h).

## Reverse proxy (the team's)

The proxy terminates TLS and forwards to `http://127.0.0.1:8080`. It must:

1. **Client addresses (`X-Forwarded-For`).** By default `serve` **ignores** X-Forwarded-For
   and X-Forwarded-Proto: the audit log and the login limits use the TCP peer's address,
   which behind a local proxy is always 127.0.0.1. Only `serve --trust-proxy-headers` makes
   uvicorn take the client address from X-Forwarded-For sent by 127.0.0.1, and then the proxy
   **must overwrite** that header with the client's address (nginx `$remote_addr`, Caddy
   `{remote_host}`), never pass a client's own header through.
   - **Never use `--trust-proxy-headers` behind a TCP/TLS forwarder such as socat.** It
     forwards the browser's bytes untouched, so any client could send its own
     X-Forwarded-For: pick a fresh address for every login attempt (getting around the
     per-IP and per-(IP, user) login limits; only the per-user limit of 20 per 10 min would
     still hold) and write any address it likes into the audit log's `ip` field.
   - **Without it** (the default, and the only safe setting behind socat) every client is
     127.0.0.1: the per-IP login limit (30 failures / 10 min) is shared, so a stranger's 30
     wrong passwords lock out everyone, the right password included, for up to 10 minutes,
     and the audit log shows 127.0.0.1 for everyone. That is the price of a forwarder that
     cannot add the header; the nginx or Caddy setup below with `--trust-proxy-headers`
     removes it.
   - The lab VM today is fronted by a socat TLS forwarder (8443 -> 127.0.0.1:8080), so its
     `/etc/mirswitch-web/web.env` does **not** pass `--trust-proxy-headers`. If the team
     replaces socat with nginx/Caddy as below, add the flag there and restart the service.
2. **Keep the `Host` header** as the browser sent it (and set `X-Forwarded-Proto`).
3. **Start the app with `--public-origin https://<the host users type>`** (in
   `/etc/mirswitch-web/web.env`, see Install). Every state change and every WebSocket handshake
   needs a same-origin `Origin`; with `--public-origin` it must equal that exactly, without it
   the app compares with the Host header. `serve` prints a warning when it is missing.
4. **Pass WebSocket upgrades** on `/ws/` (the console and the cable-cut timeline need them;
   uvicorn speaks WebSockets through the `websockets` package in requirements-web.txt).
   Timeouts: a console command may take 30 s, a socket stays open while the drawer is.
5. Use HTTPS: the session cookie is `__Host-mirweb; Secure; HttpOnly; SameSite=Strict`, which
   browsers only keep over HTTPS (`serve --insecure-cookies` exists for plain-http tests on
   the VM only).

nginx example (start the app with `--public-origin https://lab.example.org
--trust-proxy-headers`):

```nginx
server {
    listen 443 ssl;
    server_name lab.example.org;
    ssl_certificate     /etc/ssl/lab.example.org.crt;
    ssl_certificate_key /etc/ssl/lab.example.org.key;
    client_max_body_size 64k;                       # the app caps bodies at 64 KiB too

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host              $host;
        proxy_set_header X-Forwarded-For   $remote_addr;   # overwrite, never append
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;         # WebSockets (/ws/...)
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 3600s;
    }
}
# in the http block:
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
```

Caddy: `reverse_proxy 127.0.0.1:8080 { header_up X-Forwarded-For {remote_host} }` (Caddy
passes WebSockets and Host by itself), again with `--trust-proxy-headers`.

## Audit log and logrotate

Every authenticated action is one JSON line in `/var/log/mirswitch-web/audit.jsonl`:
`{ts, user, ip, action, args, result}` (passwords never: any `password` field is `***`).
State changes are written before they run (a failed write stops the action: fail-closed) and
again with the result; console commands are logged before and after; denials (401/403/413,
login failures) too. Unauthenticated denials are capped at 60 lines a minute per IP and 600
in all; past that they are counted and the next line says `{"suppressed": n}`.

Because the log is fail-closed, a full disk stops every action. Rotate it:

```sh
sudo install -m 0644 lab/web/mirswitch-web.logrotate /etc/logrotate.d/mirswitch-web
sudo logrotate -d /etc/logrotate.d/mirswitch-web      # dry run
```

(weekly or at 50 MB, 26 kept, compressed, `create 0600 lab lab`, `su lab lab`.
The app opens the file for every line, so no copytruncate or reload is needed.)

## Security model

- **Login for everything** but `/login`, `/api/login` and `/static/*` (default-deny guard,
  tested by walking every route). Login limits: 5 failures per (IP, user), 20 per user, 30 per
  IP, each per 10 min; at most 2 password checks at once (else 503 at once).
- **CSRF:** every non-GET request needs a same-origin `Origin` and `X-Requested-With: mirweb`;
  cookies are SameSite=Strict. CSP `default-src 'self'`, no external URLs in the pages.
- **No shell, anywhere.** The switch containers run privileged (SONiC needs it), so a shell
  in one is root on the VM. The console therefore is an allowlist of SONiC commands
  (`mirweb/console.py`): a charset without any shell metacharacter, a path rule, and fixed
  command forms (show topics, ping/traceroute, vtysh `show`, a few `config interface/route/
  vlan` forms, `sfputil show`, pinned `psuutil`, a fixed `vppctl show` table). Each runs as an
  argv list via `docker exec -w /tmp <switch> timeout 30 ...`, output capped at 256 KiB.
  Everything else in the app reaches the lab through the mlab Python API or fixed argv lists.
- **Limits:** console 30 lines/min, 1 command in flight and 3 tabs per user (4 commands at
  once in all); flows (Oracle) 10 runs/min per user; hardware changes 30/min per user;
  experiments 3/hour per user and one at a time; raw-data downloads 6/min and one at a time
  per user (2 packed at once in all). Cable cuts have no rate limit but run one at a time
  (each holds a 15 s measurement window).
- **Locks:** one lab job (deploy/reset/clear or an experiment) at a time. Lab jobs, cable
  cuts and Oracle volleys lock each other out (409 `{busy: <job id>, kind}`, kind naming the
  holder: `lab`, `faults` or `flows`). While any of them runs, hardware changes (409) and
  console `config ...` commands (rejected `locked`, which covers the X-ray Shut/Start and the
  Chassis breakout buttons) are refused; `show` commands and every read stay allowed. A
  hardware change or a console `config` command itself takes no lock: it is instant, and
  only refused while one of those jobs runs.
- **The service is not sandboxed by systemd** (`NoNewPrivileges` off): mlab uses sudo for
  docker, ip and nsenter, and user lab has passwordless sudo. The app is the boundary:
  treat an account as lab-operator access, and give accounts only to the team and the
  professor.

## Using it

Open the URL the proxy serves, log in. Rooms: **Fabric** (live map, click a switch for its
console, swipe a link to cut it), **Oracle** (needs fabric-mir on mir and/or fabric-b on vs),
**Chassis** and **X-ray** (mir only), **Lab** (deploy/reset/clear, and the experiment cards:
paper figure, runs, figure, raw data, Run quick/full). An experiment deploys its own fabric,
so it needs an empty lab: no mlab container at all, stopped switches and hosts left by an
interrupted run included (`GET /api/lab` says `clean`). Whenever the lab is not clean the
experiments panel offers "Clear the lab", which destroys every mlab container. A running
experiment keeps the lab locked until it ends (see Locks above); a full E3 takes hours.

## Live check

```sh
.venv/bin/pytest -m integration tests/integration/test_web_live.py -v
```

It adds a throwaway account (random name and password) to the users file, logs in, checks
`GET /api/lab` (200), an anonymous request (401), a state change without `X-Requested-With`
(403), that a failed login carrying a made-up `X-Forwarded-For` is audited with the real
peer address unless web.env passes `--trust-proxy-headers`, and a console `show version` on leaf1 (rc 0; it deploys `fabric` on vs for that only if
the lab is empty, and clears it afterwards), then removes the account. Set
`MIRWEB_LIVE_ORIGIN` if the service's `--public-origin` is not in `/etc/mirswitch-web/web.env`.
