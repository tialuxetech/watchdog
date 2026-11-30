#!/usr/bin/env python3
"""Push files to a Nodaroo (Pterodactyl) container with only a client API key.

Routes that work on Nodaroo's panel fork (verified 2026-11-27):
  GET  /api/client/servers/{id}/files/list?directory=<dir>
  GET  /api/client/servers/{id}/files/contents?file=<path>   (raw bytes)
  POST /api/client/servers/{id}/files/write?file=<path>      (the request body IS the file text)
  POST /api/client/servers/{id}/files/delete                 {"root", "files": [..]}
  PUT  /api/client/servers/{id}/startup/variable             {"key", "value"}   (fork uses PUT)
  POST /api/client/servers/{id}/settings/reinstall           202
  POST /api/client/servers/{id}/power                        {"signal": "start|restart"}
  GET  /api/client/servers/{id}/resources

NOT usable: GET .../files/upload returns a signed URL on wings-se5.nodaroo.com,
but that host sits behind a Cloudflare rule (error 1010) that rejects python
clients, and curl could not satisfy the fork's auth either. Code deploys go
through the GIT_ADDRESS startup variable instead; this tool is for one-off
files such as .env, and for checking on the server.

Usage:
  python tools/nodaroo_push.py --key ptlc_xxx put <local-file> <remote-path>
  python tools/nodaroo_push.py --key ptlc_xxx list <remote-dir>
  python tools/nodaroo_push.py --key ptlc_xxx read <remote-path>
  python tools/nodaroo_push.py --key ptlc_xxx delete <remote-path>
  python tools/nodaroo_push.py --key ptlc_xxx restart

In Git Bash on Windows, prefix the command with MSYS2_ARG_CONV_EXCL="*" or
paths starting with / get rewritten into Windows paths. Paths are relative to
the container root ("/" is the root; "/home/container" itself will not list).
"""

import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_SERVER = "15a2d4e2"  # watchdog-1
DEFAULT_BASE = "https://panel.nodaroo.com"
TIMEOUT = 30


def raw_call(base, key, method, path, body=None, content_type="text/plain"):
    """One REST call with a RAW body (Nodaroo's files/write stores the body
    verbatim and files/contents returns raw bytes - no JSON envelopes).
    Returns (status, body-text)."""
    url = base.rstrip("/") + path
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {key}")
    if content_type:
        req.add_header("Content-Type", content_type)
    req.add_header("User-Agent", "watchdog-deploy/1.0")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")[:500]
    except Exception as exc:  # noqa: BLE001 - report any transport failure
        return None, f"{type(exc).__name__}: {exc}"


def api(base, key, method, path, payload=None):
    """One REST call that speaks JSON on both sides. Returns (status, dict).

    Unlike files/write and files/contents (raw bodies, see raw_call), the
    list / power / resources routes take and return JSON."""
    body = json.dumps(payload) if payload is not None else None
    status, text = raw_call(base, key, method, path, body,
                            content_type="application/json" if body else None)
    try:
        return status, json.loads(text)
    except ValueError:
        return status, {}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--key", required=True, help="client API key (ptlc_...)")
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--base", default=DEFAULT_BASE)
    command = ap.add_subparsers(dest="command", required=True)
    p_put = command.add_parser("put", help="write a local file to the container")
    p_put.add_argument("local", type=Path)
    p_put.add_argument("remote")
    p_list = command.add_parser("list", help="list a remote directory")
    p_list.add_argument("remote")
    p_read = command.add_parser("read", help="print a remote file's contents")
    p_read.add_argument("remote")
    p_delete = command.add_parser("delete", help="delete a remote file")
    p_delete.add_argument("remote")
    command.add_parser("restart", help="restart the server and follow its state")
    args = ap.parse_args()

    srv = args.server
    base, key = args.base, args.key

    if args.command == "put":
        text = args.local.read_text(encoding="utf-8")
        path = f"/api/client/servers/{srv}/files/write?file={urllib.parse.quote(args.remote)}"
        status, body = raw_call(base, key, "POST", path, text)
        print(f"put {args.local} -> {args.remote}: HTTP {status}"
              f"{'' if status in (200, 201, 204) else f'  {body}'}")
        sys.exit(0 if status in (200, 201, 204) else 1)

    if args.command == "list":
        path = f"/api/client/servers/{srv}/files/list?directory={urllib.parse.quote(args.remote)}"
        status, body = api(base, key, "GET", path)
        if status != 200:
            sys.exit(f"list failed: HTTP {status}: {body}")
        for f in body.get("data", []):
            a = f["attributes"]
            kind = "" if a["is_file"] else "/"
            print(f"   {a['name']}{kind:1s} {a['size']:>9} B   {a['modified_at']}")
        sys.exit(0)

    if args.command == "read":
        path = f"/api/client/servers/{srv}/files/contents?file={urllib.parse.quote(args.remote)}"
        status, body = raw_call(base, key, "GET", path)
        if status != 200:
            sys.exit(f"read failed: HTTP {status}: {body}")
        print(body, end="" if body.endswith("\n") else "\n")
        sys.exit(0)

    if args.command == "delete":
        root = urllib.parse.urlparse("file://" + args.remote).path.rsplit("/", 1)
        status, body = raw_call(base, key, "POST", "/api/client/servers/{srv}/files/delete"
                                .format(srv=srv),
                                json.dumps({"root": root[0] + "/" if root[0] else "/",
                                            "files": [root[1]]}),
                                content_type="application/json")
        print(f"delete {args.remote}: HTTP {status}"
              f"{'' if status in (200, 201, 204) else f'  {body}'}")
        sys.exit(0 if status in (200, 201, 204) else 1)

    if args.command == "restart":
        status, body = api(base, key, "POST", f"/api/client/servers/{srv}/power",
                           {"signal": "restart"})
        print(f"restart: HTTP {status}")
        if status not in (200, 201, 204):
            sys.exit(f"  {body}")
        for _ in range(30):
            time.sleep(10)
            status, body = api(base, key, "GET", f"/api/client/servers/{srv}/resources")
            state = body["attributes"]["current_state"] if status == 200 else f"poll {status}"
            print(f"   state: {state}")
            if state == "running":
                sys.exit(0)
        sys.exit(1)


if __name__ == "__main__":
    main()
