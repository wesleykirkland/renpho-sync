"""A stand-in for Renpho's cloud, for the end-to-end test only.

It speaks what renpho-api 0.5.1 sends and reads (AES-128-ECB ``encryptData``
bodies, ``{"code", "msg", "data"}`` answers with encrypted ``data``) for the three
calls renpho-sync makes: login, the friends list and the friend trend
(``trendV2``, one parameter per call, at most PAGE points ending at ``endTime``,
so renpho-api pages back as it does against the real service).

The friend's weigh-ins come from DAYS_FILE, re-read on every call so the test can
add or change one between passes: a JSON list of
``{"timeStamp": <unix seconds>, "weight": 80.1, "bmi": 24.2, ...}``.

Run from the renpho-sync image (it carries renpho-api and its crypto) by
tests/e2e/compose.yml; renpho-sync reaches it through RENPHO_SYNC_RENPHO_URL.
"""

from __future__ import annotations

import base64
import json
import os
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from renpho.crypto import aes_encrypt, decrypt_response

EMAIL = os.environ["FAKE_RENPHO_EMAIL"]
PASSWORD = os.environ["FAKE_RENPHO_PASSWORD"]
FRIEND_ID = os.environ.get("FAKE_RENPHO_FRIEND_ID", "424242")
READER_ID = 1001
DAYS_FILE = os.environ.get("DAYS_FILE", "/data/days.json")
PAGE = 20


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _token() -> str:
    """A JWT-shaped token: renpho-api reads its exp claim for the 90-day expiry."""
    claims = {"sub": READER_ID, "exp": int(time.time()) + 90 * 86400}
    return ".".join([_b64(b'{"alg":"none"}'), _b64(json.dumps(claims).encode()), "sig"])


TOKEN = _token()


def _days() -> list[dict]:
    try:
        with open(DAYS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def _trend(payload: dict) -> list[dict]:
    param = payload["param"]
    end = int(payload.get("endTime") or 0) or int(time.time())
    zone = timedelta(hours=int(payload.get("timeZone") or 0))
    points = [
        {
            "groupDay": (datetime.fromtimestamp(d["timeStamp"], UTC) + zone).date().isoformat(),
            "timeStamp": d["timeStamp"],
            "value": d[param],
        }
        for d in _days()
        if param in d and d["timeStamp"] <= end
    ]
    return sorted(points, key=lambda p: p["timeStamp"], reverse=True)[:PAGE]


class Handler(BaseHTTPRequestHandler):
    def _answer(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _ok(self, data: object) -> None:
        self._answer(200, {"code": 101, "msg": "success", "data": aes_encrypt(json.dumps(data))})

    def do_GET(self) -> None:
        self._answer(200 if self.path == "/healthz" else 404, {})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        payload = decrypt_response(body["encryptData"]) if body.get("encryptData") else {}
        path = self.path.lstrip("/")
        if path == "renpho-aggregation/user/login":
            login = payload.get("login") or {}
            if (login.get("email"), login.get("password")) != (EMAIL, PASSWORD):
                self._answer(200, {"code": 50001, "msg": "wrong email or password"})
                return
            self._ok({"login": {"token": TOKEN, "id": READER_ID}, "bindingList": {}})
            return
        if self.headers.get("token") != TOKEN:
            self._answer(200, {"code": 403, "msg": "session replaced"})
            return
        if path == "RenphoHealth/app/friend/friendsList":
            self._ok({"list": [{"userId": FRIEND_ID, "accountName": "owner"}]})
        elif path == "RenphoHealth/app/friend/measure/trendV2":
            self._ok({"list": _trend(payload)})
        else:
            self._answer(404, {"code": 404, "msg": f"no stand-in for {path}"})

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"fake-renpho {self.command} {self.path}", flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
