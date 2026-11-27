#!/usr/bin/env python3
"""Push the deploy-nodaroo bundle to a Nodaroo (Pterodactyl) container.

Nodaroo's panel fork strips the file-WRITE routes (PUT /files, create-directory
-> 404) but keeps GET /files/upload, which issues a short-lived signed URL on
the Wings daemon -- the same endpoint the panel Files tab uses. Flow per file:
  1. GET /api/client/servers/{id}/files/upload?directory=<dir>  -> signed URL
  2. PUT multipart form-data (field "files") to that URL
  3. verify via GET /files/list

Needs only a client API key (Account -> API Credentials). No panel password.

Usage:
  python tools/nodaroo_push.py --key ptlc_xxx [--server 15a2d4e2]
                               [--base https://panel.nodaroo.com]
                               [--local deploy-nodaroo] [--remote /]
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from uuid import uuid4

DEFAULT_SERVER = "15a2d4e2"  # watchdog-1
DEFAULT_BASE = "https://panel.nodaroo.com"
TIMEOUT = 30


def api(base, key, method, path, payload=None):
    """One panel REST call. Returns (status, body-dict-or-text)."""
    url = base.rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "watchdog-deploy/1.0")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")[:500]
    except Exception as exc:  # noqa: BLE001 - report any transport failure
        return None, f"{type(exc).__name__}: {exc}"


def list_files(base, key, server, directory):
    path = f"/api/client/servers/{server}/files/list?directory={urllib.parse.quote(directory)}"
    return api(base, key, "GET", path)


def upload_file(base, key, server, directory, path):
    """Signed-URL upload. Returns (ok, detail)."""
    status, body = api(
        base, key, "GET",
        f"/api/client/servers/{server}/files/upload?directory={urllib.parse.quote(directory)}")
    if status != 200:
        return False, f"signed-url request failed: HTTP {status}: {body}"
    try:
        url = body["attributes"]["url"]
    except (KeyError, TypeError):
        return False, f"unexpected signed-url response: {str(body)[:200]}"

    # Wings expects multipart form-data, file field named "files".
    boundary = uuid4().hex
    head = (f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"files\"; filename=\"{path.name}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    payload = head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(url, data=payload, method="PUT")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status in (200, 201, 204), f"HTTP {resp.status}"
    except urllib.error.HTTPError as err:
        return False, f"HTTP {err.code}: {err.read().decode('utf-8', 'replace')[:300]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--key", required=True, help="client API key (ptlc_...)")
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--local", default="deploy-nodaroo")
    ap.add_argument("--remote", default="/")
    args = ap.parse_args()

    local = Path(args.local)
    files = sorted(p for p in local.rglob("*") if p.is_file())
    if not files:
        sys.exit(f"no files found under {local}")

    print(f"== connectivity check: GET files/list {args.remote}")
    status, body = list_files(args.base, args.key, args.server, args.remote)
    if status != 200:
        print(f"   FAILED: HTTP {status}\n   {body}")
        sys.exit("API unreachable or key rejected - not uploading.")
    print(f"   OK, remote has: {[f['name'] for f in body.get('data', [])] or '(empty)'}")

    failures = 0
    for path in files:
        rel = path.relative_to(local).as_posix()
        directory = args.remote + rel.rsplit("/", 1)[0] if "/" in rel else args.remote
        ok, detail = upload_file(args.base, args.key, args.server, directory, path)
        print(f"== {'OK  ' if ok else 'FAIL'} {rel} ({path.stat().st_size} B) -> {directory}"
              f"  [{detail}]")
        failures += 0 if ok else 1

    print("== verify:")
    for directory in sorted({args.remote} |
                            {args.remote + p.relative_to(local).parent.as_posix()
                             for p in files if p.parent != local}):
        status, body = list_files(args.base, args.key, args.server, directory)
        if status == 200:
            for f in body.get("data", []):
                if f.get("size") is not None:
                    print(f"   {directory}{f['name']:28s} {f.get('size', '?'):>8} B")
        else:
            print(f"   verify {directory} failed: HTTP {status}")
            failures += 1

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
