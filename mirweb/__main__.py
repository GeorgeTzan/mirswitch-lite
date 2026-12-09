"""`python -m mirweb serve [--port 8080]` | `adduser <name>` | `deluser <name>` | `users`.

serve listens on 127.0.0.1 only; the team's reverse proxy terminates TLS and exposes it.
By default X-Forwarded-For / -Proto are ignored: the audit log and the login limits use the
TCP peer's address (the proxy's, 127.0.0.1). Only with --trust-proxy-headers does uvicorn
take them from 127.0.0.1, and then the proxy MUST overwrite them (nginx: `proxy_set_header
X-Forwarded-For $remote_addr; proxy_set_header X-Forwarded-Proto $scheme; proxy_set_header
Host $host;`), never pass a client's own X-Forwarded-For through. A plain TCP/TLS forwarder
(socat) passes the client's headers untouched: never combine it with --trust-proxy-headers.
Give --public-origin (the exact https://host the team serves) so the Origin check does not
depend on the Host header.
adduser prompts for the password with getpass; changing a password ends that user's sessions.
deluser removes one account (its sessions end); the other accounts are kept. docs/web.md is
the operator guide.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

USERS = "/etc/mirswitch-web/users.json"
AUDIT = "/var/log/mirswitch-web/audit.jsonl"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m mirweb")
    ap.add_argument("--users", default=USERS, help=f"users file (default {USERS})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve", help="run the web app on 127.0.0.1")
    sp.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "::1"],
                    help="loopback only: the reverse proxy exposes it")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("--audit", default=AUDIT, help=f"audit log (default {AUDIT})")
    sp.add_argument("--insecure-cookies", action="store_true",
                    help="no Secure flag on the session cookie (plain-http testing on the VM only)")
    sp.add_argument("--public-origin", help="exact origin users load the app from, "
                    "e.g. https://lab.example.org (default: whatever the Host header says)")
    sp.add_argument("--trust-proxy-headers", action="store_true",
                    help="take the client address from X-Forwarded-For (and the scheme from "
                    "X-Forwarded-Proto) sent by 127.0.0.1. Only behind a proxy that overwrites "
                    "them (nginx/Caddy as in docs/web.md); never behind a TCP forwarder such as "
                    "socat, which passes a client's own header through (default: ignored)")
    au =sub.add_parser("adduser", help="add a user or change a password (prompts)")
    au.add_argument("name")
    du = sub.add_parser("deluser", help="remove a user (their sessions end)")
    du.add_argument("name")
    sub.add_parser("users", help="list the user names")
    args = ap.parse_args(argv)
    if args.cmd in ("deluser", "users"):
        from mirweb.auth import UserStore
        store = UserStore(args.users)
        try:
            if args.cmd == "users":
                print("\n".join(store.names()) or "(no users)")
                return 0
            if not store.remove(args.name):
                print(f"mirweb: no user {args.name} in {args.users}", file=sys.stderr)
                return 2
        except (ValueError, OSError) as e:
            print(f"mirweb: {e}", file=sys.stderr)
            return 2
        print(f"mirweb: user {args.name} removed from {args.users}")
        return 0
    if args.cmd == "adduser":
        from mirweb.auth import UserStore
        pw = getpass.getpass(f"password for {args.name}: ")
        if pw != getpass.getpass("again: "):
            print("mirweb: passwords differ; nothing changed", file=sys.stderr)
            return 2
        if len(pw) < 12:
            print("mirweb: use at least 12 characters; nothing changed", file=sys.stderr)
            return 2
        try:
            UserStore(args.users).add(args.name, pw)
        except (ValueError, OSError) as e:
            print(f"mirweb: {e}", file=sys.stderr)
            return 2
        print(f"mirweb: user {args.name} saved in {args.users}")
        return 0
    if not args.public_origin:
        print("mirweb: warning: no --public-origin. The Origin check then trusts the Host header. "
              "See docs/web.md.", file=sys.stderr)
    if args.trust_proxy_headers:
        print("mirweb: trusting X-Forwarded-For/-Proto from 127.0.0.1: the proxy in front MUST "
              "overwrite them (a TCP forwarder such as socat does not; then any client picks its "
              "own address for the login limits and the audit log). See docs/web.md.",
              file=sys.stderr)
    else:
        print("mirweb: X-Forwarded-For is ignored (no --trust-proxy-headers): behind a local "
              "proxy every client is 127.0.0.1, so the per-IP login limit (30 failures / 10 min) "
              "is shared by all clients. See docs/web.md.", file=sys.stderr)
    import uvicorn

    from mirweb.app import Settings, create_app
    app = create_app(Settings(users_path=args.users, audit_path=args.audit, repo_root=REPO,
                              secure_cookies=not args.insecure_cookies,
                              public_origin=args.public_origin))
    proxy = ({"proxy_headers": True, "forwarded_allow_ips": "127.0.0.1"} if args.trust_proxy_headers
             else {"proxy_headers": False})
    uvicorn.run(app, host=args.host, port=args.port, **proxy, log_level="info",
                ws_max_size=8192,  # console/timeline messages are tiny (console.MAX_MESSAGE)
                h11_max_incomplete_event_size=16 * 1024)
    return 0


if __name__ == "__main__":
    sys.exit(main())
