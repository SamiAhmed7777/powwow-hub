"""Shared helpers for the test-suite (stdlib only)."""
import json
import pathlib
import sys
import tempfile
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from powwow.api import App  # noqa: E402
from powwow.db import Database  # noqa: E402

SETUP_KEY = "ABCD-EFGH-JKLM-NPQR"
PIN = "246810"
# Fri 2026-08-14 13:00 MDT Grand Entry = 19:00Z; window 17:00Z-20:00Z.
IN_WINDOW = datetime(2026, 8, 14, 18, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, *args) -> datetime:
        self.now = datetime(*args, tzinfo=timezone.utc)
        return self.now


def make_app(tmpdir, static_dir=None, setup_key=SETUP_KEY, now=IN_WINDOW):
    db = Database(str(pathlib.Path(tmpdir) / "powwow.sqlite3"))
    clock = Clock(now)
    app = App(db, static_dir or (ROOT / "powwow" / "static"), setup_key=setup_key, clock=clock)
    return app, clock


def call(app, method, path, body=None, token=None, peer="203.0.113.9", headers=None, raw=None):
    request_headers = dict(headers or {})
    if token:
        request_headers["Authorization"] = "Bearer " + token
    if raw is None:
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
    resp = app.handle(method, path, request_headers, raw, peer)
    data = None
    if resp.data and resp.content_type.startswith("application/json"):
        data = json.loads(resp.data.decode("utf-8"))
    return resp.status, data, resp


__all__ = ["ROOT", "SETUP_KEY", "PIN", "IN_WINDOW", "Clock", "make_app", "call", "tempfile", "timezone"]
