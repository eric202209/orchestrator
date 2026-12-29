#!/usr/bin/env python3
"""Check a running installation over HTTP, without a model server.

    installation_check.py URL EMAIL PASSWORD first   register, create a project
    installation_check.py URL EMAIL PASSWORD again   the same account and project
                                                     are there after a restart

EMAIL must be in ADMIN_EMAILS. Uses only the Python standard library.
"""

import http.cookiejar
import json
import sys
import time
import urllib.request

PROJECT = "installation check"  # as the API stores it


def main(url: str, email: str, password: str, stage: str) -> None:
    if stage not in ("first", "again"):
        raise SystemExit(__doc__)
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )

    def call(path: str, body: dict | None = None) -> bytes:
        request = urllib.request.Request(
            url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with opener.open(request, timeout=30) as response:
            return response.read()

    account = {"email": email, "password": password}
    if b'<div id="root"' not in call("/"):
        raise SystemExit("the dashboard is not served")
    if stage == "first":
        call("/api/v1/auth/register", account)
    call("/api/v1/auth/session/login", account)
    if stage == "first":
        call("/api/v1/projects", {"name": PROJECT})
    projects = json.loads(call("/api/v1/projects"))
    if [item["name"] for item in projects] != [PROJECT]:
        raise SystemExit(f"unexpected projects: {projects}")

    # The Worker answers some seconds after the API.
    deadline = time.monotonic() + 60
    while True:
        parts = json.loads(call("/api/v1/ops/health"))["components"]
        waiting = [
            n for n in ("database", "redis", "celery") if parts[n]["status"] != "ok"
        ]
        if not waiting or time.monotonic() > deadline:
            break
        time.sleep(2)
    print(json.dumps(parts, sort_keys=True))
    print(json.dumps(json.loads(call("/health")), sort_keys=True))
    if waiting:
        raise SystemExit(f"not healthy: {waiting}")
    print("INSTALLATION_CHECK=PASS")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
