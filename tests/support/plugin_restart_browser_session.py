"""Synthetic private HTTP clients sharing a cookie across a real PID 1 process replacement."""

from __future__ import annotations

import http.client
import json
import os
import time
from http.cookies import SimpleCookie
from urllib.parse import urlencode
from uuid import uuid4

HOST = "healthos.localhost:8000"
TOKEN = os.environ["APP_UI_TOKEN"]


def request(method, path, *, cookie=None, form=None, authenticate=False):
    client = http.client.HTTPConnection("app", 8000, timeout=3)
    headers = {"Host": HOST}
    if authenticate:
        headers["Authorization"] = f"Bearer {TOKEN}"
    if cookie is not None:
        headers["Cookie"] = cookie
    if form is not None:
        headers["Origin"] = f"http://{HOST}"
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        client.request(method, path, body=urlencode(form) if form else None, headers=headers)
        response = client.getresponse()
        return response.status, response.headers, response.read()
    finally:
        client.close()


def wait_status(predicate):
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        try:
            code, _, data = request("GET", "/status", authenticate=True)
            if code == 200:
                result = json.loads(data)
                if predicate(result):
                    return result
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    raise RuntimeError("new generation unavailable")


def login():
    status, headers, _ = request("POST", "/login", form={"token": TOKEN, "next": "/"})
    assert status == 303
    jar = SimpleCookie()
    jar.load(headers["Set-Cookie"])
    (morsel,) = jar.values()
    assert morsel["httponly"] and morsel["samesite"].lower() == "strict"
    return f"{morsel.key}={morsel.value}"


def run():
    initial = wait_status(lambda status: status["ready"])
    assert initial["parent"] == 1 and initial["operation"] is None
    first, unrelated = login(), login()
    assert first != unrelated
    assert request("GET", "/status", cookie=first)[0] == 200
    assert request("GET", "/status", cookie=unrelated)[0] == 200
    op = str(uuid4())
    assert request("POST", f"/restart/{op}", cookie=first)[0] == 200
    planned = wait_status(lambda status: status["generation"] == initial["generation"] + 1)
    assert planned["operation"] == op and planned["parent"] == 1
    # Independent HTTP connections represent two tabs using the identical original cookie.
    for _ in range(2):
        assert request("GET", "/status", cookie=first)[0] == 200
    assert request("GET", "/status", cookie=unrelated)[0] == 401
    print("PLANNED_TRANSFER_VERIFIED", flush=True)
    ordinary = wait_status(lambda status: status["generation"] == planned["generation"] + 1)
    assert ordinary["operation"] is None
    assert request("GET", "/status", cookie=first)[0] == 401
    assert request("GET", "/status", cookie=unrelated)[0] == 401
    print("ORDINARY_LOGIN_REQUIRED", flush=True)


if __name__ == "__main__":
    run()
