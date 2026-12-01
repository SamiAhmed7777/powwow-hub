"""HTTP layer: routing, auth, validation entry points, static files.

Every rule lives in core.py; this module reads/writes SQLite and shapes JSON.
Run with `python3 -m powwow` (see __main__.py).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from . import core, payments
from .core import ApiError
from .db import Database

APP_NAME = "Powwow Hub"
VERSION = "1.0.1"
MAX_BODY_BYTES = 64 * 1024
DRAIN_MAX_BYTES = MAX_BODY_BYTES * 4  # most of a refused body that is read before the answer
DRAIN_SECONDS = 2.0  # how long a refused body is given to finish arriving
SETUP_KEY_OPEN = "open"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(self), geolocation=(), microphone=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
        "media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
        "form-action 'self'; object-src 'none'"
    ),
}


# --------------------------------------------------------------------------- #
# Build fingerprint
# --------------------------------------------------------------------------- #
#
# VERSION is a label people choose; two releases may share one. `build` is
# what actually runs: a digest of the package tree this process was started
# from, read once at import. /api/health reports it, so a deploy can tell the
# release it just shipped from the one that was live before, and prove a
# rollback by the same measure.


def tree_digest(root: Path, *attached: Path) -> str:
    """First 16 hex digits of sha256 over a directory tree.

    Every regular file under `root` counts, except bytecode (`__pycache__`
    directories and `*.pyc`), ordered by its path relative to `root`. Each
    file contributes its relative POSIX path and its bytes, both length
    prefixed, so no combination of names and contents can read as another.
    `attached` files outside the tree (the `serve.py` entry point) count
    under their file name; a missing one is skipped. Only relative paths are
    used, so the same tree gives the same digest wherever it is unpacked.
    """
    root = Path(root)
    files = sorted(
        (p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    entries = [(p.relative_to(root).as_posix(), p) for p in files]
    entries += [(p.name, p) for p in attached if p.is_file()]
    digest = hashlib.sha256()
    for name, path in entries:
        data = path.read_bytes()
        encoded = name.encode("utf-8")
        digest.update(len(encoded).to_bytes(2, "big"))
        digest.update(encoded)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()[:16]


_PACKAGE_DIR = Path(__file__).resolve().parent
BUILD = tree_digest(_PACKAGE_DIR, _PACKAGE_DIR.parent / "serve.py")


# --------------------------------------------------------------------------- #
# Small plumbing
# --------------------------------------------------------------------------- #


class Request:
    __slots__ = ("method", "path", "query", "body", "headers", "client_ip")

    def __init__(self, method: str, path: str, query: dict, body: Any, headers, client_ip: str):
        self.method = method
        self.path = path
        self.query = query
        self.body = body
        self.headers = headers
        self.client_ip = client_ip

    def qs(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.query.get(name, default)


class Response:
    __slots__ = ("status", "data", "content_type", "headers")

    def __init__(self, status: int, data: bytes, content_type: str, headers: Optional[dict] = None):
        self.status = status
        self.data = data
        self.content_type = content_type
        self.headers = headers or {}


def json_response(status: int, payload: Any, headers: Optional[dict] = None) -> Response:
    """An API answer. ``payload`` is an object for almost every route; the
    public payment methods are a bare list, as they are in Conference Hub."""

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    extra = {"Cache-Control": "no-store"}
    if headers:
        extra.update(headers)
    return Response(status, body, "application/json; charset=utf-8", extra)


def _reject_constant(name: str) -> None:
    raise ValueError("non-finite JSON constant: {}".format(name))


def parse_json_body(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
        value = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ApiError(400, "bad_json", "Request body must be valid JSON: {}".format(exc))
    if not isinstance(value, dict):
        raise ApiError(400, "bad_json", "Request body must be a JSON object")
    return value


def normalise_key(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def normalize_ip(raw: str) -> str:
    """Canonical client key for rate limiting; IPv6 is folded to /64 so one
    subscriber cannot rotate a /128 to escape a limit."""
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return raw.strip() or "unknown"
    if ip.version == 6 and not ip.is_loopback:
        return str(ipaddress.ip_network("{}/64".format(ip), strict=False).network_address)
    return str(ip)


def client_ip(headers, peer: str) -> str:
    """The real client address. X-Forwarded-For is trusted ONLY when the TCP
    peer is loopback (our reverse proxy binds there); otherwise the peer is
    its own address and a forged header is ignored. Rightmost entry wins
    because an appending proxy adds the address it observed last."""
    peer_ip = peer.rsplit("%", 1)[0]
    try:
        loopback = ipaddress.ip_address(peer_ip).is_loopback
    except ValueError:
        loopback = False
    if loopback:
        forwarded = headers.get("X-Forwarded-For", "")
        for part in reversed([p.strip() for p in forwarded.split(",")]):
            if part:
                return normalize_ip(part)
    return normalize_ip(peer_ip)


class RateLimiter:
    """Sliding-window counter per key, in memory (resets on restart)."""

    def __init__(self) -> None:
        self._buckets: dict = {}
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window_s: float) -> tuple:
        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and now - bucket[0] > window_s:
                bucket.popleft()
            if len(bucket) >= limit:
                return False, max(1, int(window_s - (now - bucket[0])) + 1)
            bucket.append(now)
            if len(self._buckets) > 10000:
                self._sweep(now)
            return True, 0

    def refund(self, key: str) -> None:
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket:
                bucket.pop()

    def _sweep(self, now: float) -> None:
        stale = [k for k, v in self._buckets.items() if not v or now - v[-1] > 3600]
        for key in stale:
            del self._buckets[key]


# --------------------------------------------------------------------------- #
# The application
# --------------------------------------------------------------------------- #


class App:
    def __init__(
        self,
        db: Database,
        static_dir,
        *,
        setup_key: Optional[str] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        self.static_dir = Path(static_dir).resolve()
        self.clock = clock
        self.staff_sessions: dict = {}
        self._staff_lock = threading.Lock()
        self.rate = RateLimiter()
        self.setup_key_open = setup_key == SETUP_KEY_OPEN
        if not self.setup_key_open and not self.get_event():
            if setup_key:
                self.db.meta_set("setup_key", setup_key)
            elif self.db.meta_get("setup_key") is None:
                self.db.meta_set("setup_key", core.format_setup_key())
        self.routes = self._build_routes()

    def setup_key_hint(self) -> Optional[str]:
        """The one-time setup key, only while the instance is unclaimed."""
        if self.setup_key_open:
            return SETUP_KEY_OPEN
        return None if self.get_event() else self.db.meta_get("setup_key")

    # -- clocks and lookups ------------------------------------------------- #

    def now(self) -> datetime:
        return self.clock() if self.clock else datetime.now(timezone.utc)

    def get_event(self) -> Optional[dict]:
        row = self.db.one("SELECT * FROM event WHERE id = 1")
        return dict(row) if row else None

    def require_event(self) -> dict:
        ev = self.get_event()
        if not ev:
            raise ApiError(409, "not_setup", "This instance has not been set up yet.")
        return ev

    @staticmethod
    def rules_of(ev: dict) -> dict:
        return json.loads(ev["rules_json"])

    @staticmethod
    def tz_of(ev: dict) -> ZoneInfo:
        return ZoneInfo(ev["tz"])

    # -- staff sign-in ------------------------------------------------------ #

    @staticmethod
    def bearer(headers) -> Optional[str]:
        value = headers.get("Authorization", "")
        if not value.lower().startswith("bearer "):
            return None
        token = value[7:].strip()
        return token or None

    def require_staff(self, req: Request) -> str:
        token = self.bearer(req.headers)
        if not token:
            raise ApiError(401, "unauthorized", "Staff sign-in required.")
        now = time.monotonic()
        with self._staff_lock:
            expires = self.staff_sessions.get(token)
            if expires is None:
                raise ApiError(401, "unauthorized", "Staff sign-in required.")
            if expires < now:
                del self.staff_sessions[token]
                raise ApiError(401, "session_expired", "Staff sign-in expired. Enter the PIN again.")
        return token

    # -- serializers -------------------------------------------------------- #

    def session_public(self, row, rules: dict, tz: ZoneInfo, now: datetime) -> dict:
        s = dict(row)
        times = core.session_times(s, rules, tz)
        return {
            "id": s["id"],
            "label": s["label"],
            "date": s["date"],
            "grand_entry": s["grand_entry"],
            "notes": s["notes"],
            "starts_at": core.utc_now_iso(times["starts"]),
            "checkin_opens_at": core.utc_now_iso(times["opens"]),
            "checkin_closes_at": core.utc_now_iso(times["closes"]),
            "status": core.session_status(s, rules, tz, now),
        }

    @staticmethod
    def category_public(row) -> dict:
        return {
            "id": row["id"],
            "division": row["division"],
            "age_group": row["age_group"],
            "style": row["style"],
            "name": row["name"],
            "archived": bool(row["archived"]),
        }

    def list_sessions(self, include_archived: bool = False) -> list:
        sql = "SELECT * FROM sessions"
        if not include_archived:
            sql += " WHERE archived = 0"
        sql += " ORDER BY date, grand_entry, id"
        return self.db.all(sql)

    def list_categories(self, include_archived: bool = False) -> list:
        sql = "SELECT * FROM categories"
        if not include_archived:
            sql += " WHERE archived = 0"
        sql += " ORDER BY sort_order, id"
        return self.db.all(sql)

    def list_dancers(self, status: Optional[str] = None) -> list:
        sql = (
            "SELECT d.*, c.name AS category_name, c.division, c.age_group, c.style "
            "FROM dancers d JOIN categories c ON c.id = d.category_id"
        )
        params: tuple = ()
        if status:
            sql += " WHERE d.status = ?"
            params = (status,)
        sql += " ORDER BY d.number"
        return self.db.all(sql, params)

    def points_totals(self, subject_type: str) -> dict:
        rows = self.db.all(
            "SELECT subject_id, SUM(points) AS points FROM ledger WHERE subject_type = ? GROUP BY subject_id",
            (subject_type,),
        )
        return {r["subject_id"]: int(r["points"] or 0) for r in rows}

    def ledger_entries(
        self, subject_type: str, subject_id: int, limit: int = 100, conn=None
    ) -> list:
        c = conn or self.db.connect()
        rows = c.execute(
            "SELECT l.*, s.label AS session_label, s.date AS session_date, s.grand_entry AS session_time, "
            "EXISTS (SELECT 1 FROM ledger r WHERE r.reverses_id = l.id) AS reversed "
            "FROM ledger l LEFT JOIN sessions s ON s.id = l.session_id "
            "WHERE l.subject_type = ? AND l.subject_id = ? ORDER BY l.id DESC LIMIT ?",
            (subject_type, subject_id, limit),
        ).fetchall()
        return [self.ledger_public(r) for r in rows]

    @staticmethod
    def ledger_public(row) -> dict:
        session = None
        if row["session_id"] is not None:
            session = {
                "id": row["session_id"],
                "label": row["session_label"],
                "date": row["session_date"],
                "grand_entry": row["session_time"],
            }
        return {
            "id": row["id"],
            "session": session,
            "points": row["points"],
            "reason": row["reason"],
            "note": row["note"],
            "reversed": bool(row["reversed"]),
            "reverses_id": row["reverses_id"],
            "created_at": row["created_at"],
        }

    def dancer_public(self, dancer_id: int, *, with_phone: bool = False) -> dict:
        row = self.db.one(
            "SELECT d.*, c.name AS category_name, c.division, c.age_group, c.style "
            "FROM dancers d JOIN categories c ON c.id = d.category_id WHERE d.id = ?",
            (dancer_id,),
        )
        if not row:
            raise ApiError(404, "not_found", "No dancer with that id.")
        points = self.points_totals("dancer").get(dancer_id, 0)
        rank = self.db.one(
            "SELECT COUNT(*) + 1 AS rank FROM ("
            "  SELECT d.id, COALESCE((SELECT SUM(points) FROM ledger l "
            "    WHERE l.subject_type = 'dancer' AND l.subject_id = d.id), 0) AS p"
            "  FROM dancers d WHERE d.category_id = ? AND d.status = 'active'"
            ") WHERE p > ?",
            (row["category_id"], points),
        )["rank"]
        checkins = self.db.all(
            "SELECT c.session_id, c.checked_at, c.forced, s.label, s.date, s.grand_entry "
            "FROM checkins c JOIN sessions s ON s.id = c.session_id "
            "WHERE c.dancer_id = ? ORDER BY c.checked_at, c.id",
            (dancer_id,),
        )
        out = {
            "id": row["id"],
            "number": row["number"],
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "name": "{} {}".format(row["first_name"], row["last_name"]),
            "affiliation": row["affiliation"],
            "category": {
                "id": row["category_id"],
                "name": row["category_name"],
                "division": row["division"],
                "age_group": row["age_group"],
                "style": row["style"],
            },
            "status": row["status"],
            "points": points,
            "rank": rank if row["status"] == "active" else None,
            "checkins": [
                {
                    "session_id": c["session_id"],
                    "label": c["label"],
                    "date": c["date"],
                    "grand_entry": c["grand_entry"],
                    "checked_at": c["checked_at"],
                    "forced": bool(c["forced"]),
                }
                for c in checkins
            ],
            "created_at": row["created_at"],
        }
        if with_phone:
            out["phone"] = row["phone"]
        return out

    def campsite_public(self, row, *, with_id: bool = False) -> dict:
        out = {
            "code": row["code"],
            "lead_name": row["lead_name"],
            "phone": row["phone"],
            "party_size": row["party_size"],
            "unit_type": row["unit_type"],
            "unit_detail": row["unit_detail"],
            "power": bool(row["power"]),
            "arrival_date": row["arrival_date"],
            "notes": row["notes"],
            "status": row["status"],
            "spot": row["spot"],
            "created_at": row["created_at"],
            "checked_in_at": row["checked_in_at"],
            "checked_out_at": row["checked_out_at"],
        }
        if with_id:
            out["id"] = row["id"]
        return out

    def vendor_public(self, row, *, with_id: bool = False) -> dict:
        out = {
            "code": row["code"],
            "name": row["name"],
            "contact_name": row["contact_name"],
            "phone": row["phone"],
            "vendor_type": row["vendor_type"],
            "goods": row["goods"],
            "spaces": row["spaces"],
            "booth_detail": row["booth_detail"],
            "power": bool(row["power"]),
            "arrival_date": row["arrival_date"],
            "notes": row["notes"],
            "status": row["status"],
            "booth": row["booth"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "checked_in_at": row["checked_in_at"],
            "checked_out_at": row["checked_out_at"],
        }
        if with_id:
            out["id"] = row["id"]
        return out

    def drum_group_public(self, row, *, with_id: bool = False, points: Optional[int] = None) -> dict:
        """One drum group, as the public pass and the desk both read it.

        A group is one registration with a leader's contact details and a size;
        its members are not tracked individually in this version.
        """
        out = {
            "code": row["code"],
            "name": row["name"],
            "contact_name": row["contact_name"],
            "phone": row["phone"],
            "group_size": row["group_size"],
            "drums": row["drums"],
            "notes": row["notes"],
            "status": row["status"],
            "drum": row["drum"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "checked_in_at": row["checked_in_at"],
            "checked_out_at": row["checked_out_at"],
        }
        if points is not None:
            out["points"] = points
        if with_id:
            out["id"] = row["id"]
        return out

    def drum_group_staff(self, row) -> dict:
        """A drum group for the desk: its id, points total and check-in history."""
        group_id = row["id"]
        out = self.drum_group_public(
            row, with_id=True, points=self.points_totals("drum_group").get(group_id, 0)
        )
        rows = self.db.all(
            "SELECT c.session_id, c.checked_at, s.label, s.date, s.grand_entry "
            "FROM drum_checkins c JOIN sessions s ON s.id = c.session_id "
            "WHERE c.drum_group_id = ? ORDER BY c.checked_at, c.id",
            (group_id,),
        )
        out["checkins"] = [
            {
                "session_id": r["session_id"],
                "label": r["label"],
                "date": r["date"],
                "grand_entry": r["grand_entry"],
                "checked_at": r["checked_at"],
            }
            for r in rows
        ]
        return out

    def royalty_public(self, row, totals: Optional[dict] = None) -> dict:
        if totals is None:
            totals = self.points_totals("royalty")
        return {
            "id": row["id"],
            "number": row["number"],
            "name": row["name"],
            "title": row["title"],
            "division": row["division"],
            "notes": row["notes"],
            "status": row["status"],
            "points": totals.get(row["id"], 0),
            "created_at": row["created_at"],
        }

    def royalty_standings(self) -> list:
        rows = [self.royalty_public(r) for r in self.db.all("SELECT * FROM royalty ORDER BY id")]
        active = core.assign_ranks(
            [
                {"id": r["id"], "number": r["number"], "name": r["name"], "points": r["points"]}
                for r in rows
                if r["status"] == "active"
            ]
        )
        by_id = {r["id"]: r for r in rows}
        return [dict(by_id[a["id"]], rank=a["rank"]) for a in active]

    def standings(self) -> dict:
        totals = self.points_totals("dancer")
        checkin_counts = {
            r["dancer_id"]: r["n"]
            for r in self.db.all("SELECT dancer_id, COUNT(*) AS n FROM checkins GROUP BY dancer_id")
        }
        dancers = [d for d in self.list_dancers(status="active")]
        sections = []
        for cat in self.list_categories():
            rows = [
                {
                    "id": d["id"],
                    "number": d["number"],
                    "name": "{} {}".format(d["first_name"], d["last_name"]),
                    "points": totals.get(d["id"], 0),
                    "checkins": checkin_counts.get(d["id"], 0),
                }
                for d in dancers
                if d["category_id"] == cat["id"]
            ]
            sections.append({"category": self.category_public(cat), "rows": core.assign_ranks(rows)})
        return {"categories": sections, "royalty": self.royalty_standings()}

    def audit(self, conn, actor: str, action: str, detail: str = "") -> None:
        conn.execute(
            "INSERT INTO audit (at, actor, action, detail) VALUES (?, ?, ?, ?)",
            (core.utc_now_iso(), actor, action, detail[:300]),
        )

    # -- request body helpers ----------------------------------------------- #

    @staticmethod
    def qs_int(value: Optional[str], field: str, *, lo: int, hi: int, default: Optional[int] = None) -> Optional[int]:
        """Query strings are always text; accept a plain decimal integer only."""
        if value is None or value == "":
            return default
        if not re.fullmatch(r"-?\d{1,12}", value):
            raise ApiError(400, "invalid", "{} must be a whole number".format(field))
        number = int(value)
        if not lo <= number <= hi:
            raise ApiError(400, "out_of_range", "{} must be between {} and {}".format(field, lo, hi))
        return number

    def _category_id(self, value: Any) -> int:
        cat_id = core.clean_int(value, "category_id", lo=1, hi=10**9)
        if not self.db.one("SELECT 1 FROM categories WHERE id = ? AND archived = 0", (cat_id,)):
            raise ApiError(400, "invalid", "That category is not available.")
        return cat_id

    def _dancer_fields(self, body: dict) -> dict:
        return {
            "first_name": core.clean_text(body.get("first_name"), "first_name", max_len=core.LIMITS["name"], required=True),
            "last_name": core.clean_text(body.get("last_name"), "last_name", max_len=core.LIMITS["name"], required=True),
            "category_id": self._category_id(body.get("category_id")),
            "affiliation": core.clean_text(body.get("affiliation"), "affiliation", max_len=core.LIMITS["affiliation"]),
            "phone": core.clean_phone(body.get("phone")),
        }

    def _campsite_fields(self, body: dict, ev: dict, current: Optional[dict] = None) -> dict:
        def pick(key: str, cleaner: Callable, default: Any) -> Any:
            if key in body:
                return cleaner(body[key])
            if current is not None:
                return current[key]
            return default() if callable(default) else default

        unit_type = pick("unit_type", lambda v: core.clean_choice(v, "unit_type", core.UNIT_TYPES), None)
        if unit_type is None:
            raise ApiError(400, "missing", "unit_type is required")
        arrival = pick("arrival_date", lambda v: core.clean_date(v, "arrival_date"), None)
        if arrival is None:
            raise ApiError(400, "missing", "arrival_date is required")
        first = core.date_shift(ev["start_date"], -1)
        if not first <= arrival <= ev["end_date"]:
            raise ApiError(
                400,
                "out_of_range",
                "arrival_date must fall between {} and {}".format(first, ev["end_date"]),
            )
        return {
            "lead_name": pick(
                "lead_name",
                lambda v: core.clean_text(v, "lead_name", max_len=core.LIMITS["name"], required=True),
                None,
            ),
            "phone": pick("phone", lambda v: core.clean_phone(v, required=True), None),
            "party_size": pick("party_size", lambda v: core.clean_int(v, "party_size", lo=1, hi=40), None),
            "unit_type": unit_type,
            "unit_detail": pick(
                "unit_detail", lambda v: core.clean_text(v, "unit_detail", max_len=core.LIMITS["unit_detail"]), ""
            ),
            "power": pick("power", lambda v: core.clean_bool(v, "power"), False),
            "arrival_date": arrival,
            "notes": pick("notes", lambda v: core.clean_text(v, "notes", max_len=core.LIMITS["campsite_notes"]), ""),
        }

    def _vendor_fields(self, body: dict, ev: dict, current: Optional[dict] = None) -> dict:
        def pick(key: str, cleaner: Callable, default: Any) -> Any:
            if key in body:
                return cleaner(body[key])
            if current is not None:
                return current[key]
            return default() if callable(default) else default

        vendor_type = pick("vendor_type", lambda v: core.clean_choice(v, "vendor_type", core.VENDOR_TYPES), None)
        if vendor_type is None:
            raise ApiError(400, "missing", "vendor_type is required")
        arrival = pick("arrival_date", lambda v: core.clean_date(v, "arrival_date"), None)
        if arrival is None:
            raise ApiError(400, "missing", "arrival_date is required")
        first = core.date_shift(ev["start_date"], -1)
        if not first <= arrival <= ev["end_date"]:
            raise ApiError(
                400,
                "out_of_range",
                "arrival_date must fall between {} and {}".format(first, ev["end_date"]),
            )
        return {
            "name": pick("name", lambda v: core.clean_text(v, "name", max_len=core.LIMITS["name"], required=True), None),
            "contact_name": pick(
                "contact_name", lambda v: core.clean_text(v, "contact_name", max_len=core.LIMITS["name"], required=True), None
            ),
            "phone": pick("phone", lambda v: core.clean_phone(v, required=True), None),
            "vendor_type": vendor_type,
            "goods": pick("goods", lambda v: core.clean_text(v, "goods", max_len=core.LIMITS["vendor_goods"]), ""),
            "spaces": pick("spaces", lambda v: core.clean_int(v, "spaces", lo=1, hi=10), 1),
            "booth_detail": pick(
                "booth_detail", lambda v: core.clean_text(v, "booth_detail", max_len=core.LIMITS["booth_detail"]), ""
            ),
            "power": pick("power", lambda v: core.clean_bool(v, "power"), False),
            "arrival_date": arrival,
            "notes": pick("notes", lambda v: core.clean_text(v, "notes", max_len=core.LIMITS["vendor_notes"]), ""),
        }

    def _drum_group_fields(self, body: dict, current: Optional[dict] = None) -> dict:
        """The questions a drum group's leader answers, on the phone or at the desk."""
        def pick(key: str, cleaner: Callable, default: Any) -> Any:
            if key in body:
                return cleaner(body[key])
            if current is not None:
                return current[key]
            return default() if callable(default) else default

        return {
            "name": pick("name", lambda v: core.clean_text(v, "name", max_len=core.LIMITS["name"], required=True), None),
            "contact_name": pick(
                "contact_name", lambda v: core.clean_text(v, "contact_name", max_len=core.LIMITS["name"], required=True), None
            ),
            "phone": pick("phone", lambda v: core.clean_phone(v, required=True), None),
            "group_size": pick("group_size", lambda v: core.clean_int(v, "group_size", lo=1, hi=40), 1),
            "drums": pick("drums", lambda v: core.clean_int(v, "drums", lo=1, hi=10), 1),
            "notes": pick(
                "notes", lambda v: core.clean_text(v, "notes", max_len=core.LIMITS["drum_group_notes"]), ""
            ),
        }


    def _session_fields(self, body: dict, current: Optional[dict] = None) -> dict:
        def pick(key: str, cleaner: Callable) -> Any:
            if key in body:
                return cleaner(body[key])
            if current is not None:
                return current[key]
            raise ApiError(400, "missing", "{} is required".format(key))

        return {
            "label": pick("label", lambda v: core.clean_text(v, "label", max_len=core.LIMITS["session_label"], required=True)),
            "date": pick("date", lambda v: core.clean_date(v, "date")),
            "grand_entry": pick("grand_entry", lambda v: core.clean_time(v, "grand_entry")),
            "notes": pick("notes", lambda v: core.clean_text(v, "notes", max_len=core.LIMITS["session_notes"])),
        }

    def _category_fields(self, body: dict, current: Optional[dict] = None) -> dict:
        def pick(key: str) -> str:
            if key in body:
                return core.clean_category_fields(body[key], key)
            if current is not None:
                return current[key]
            raise ApiError(400, "missing", "{} is required".format(key))

        return {
            "division": pick("division"),
            "age_group": pick("age_group"),
            "style": pick("style"),
            "name": pick("name"),
        }

    def _royalty_fields(self, body: dict, current: Optional[dict] = None) -> dict:
        def pick(key: str, cleaner: Callable, missing: Any = "") -> Any:
            if key in body:
                return cleaner(body[key])
            if current is not None:
                return current[key]
            return missing

        return {
            "name": pick("name", lambda v: core.clean_text(v, "name", max_len=core.LIMITS["name"], required=True), None),
            "title": pick("title", lambda v: core.clean_text(v, "title", max_len=core.LIMITS["royalty_title"])),
            "division": pick("division", lambda v: core.clean_text(v, "division", max_len=core.LIMITS["royalty_division"])),
            "number": pick("number", lambda v: core.clean_int(v, "number", lo=1, hi=99999, required=False)),
        }

    # ------------------------------------------------------------------ #
    # Public handlers
    # ------------------------------------------------------------------ #

    def h_health(self, req: Request) -> Response:
        return json_response(
            200,
            {
                "ok": True,
                "app": APP_NAME,
                "version": VERSION,
                "build": BUILD,
                "setup_required": not self.get_event(),
            },
        )

    def h_bootstrap(self, req: Request) -> Response:
        ev = self.get_event()
        now = self.now()
        if not ev:
            return json_response(
                200, {"setup_required": True, "setup_key_required": not self.setup_key_open, "now": core.utc_now_iso(now)}
            )
        rules = self.rules_of(ev)
        tz = self.tz_of(ev)
        sessions = [self.session_public(r, rules, tz, now) for r in self.list_sessions()]
        payload = {
            "setup_required": False,
            "app": {"name": APP_NAME, "version": VERSION},
            "event": {
                "name": ev["name"],
                "location": ev["location"],
                "start_date": ev["start_date"],
                "end_date": ev["end_date"],
                "tz": ev["tz"],
            },
            "rules": rules,
            "now": core.utc_now_iso(now),
            "active_session_id": core.pick_active_session([dict(r) for r in self.list_sessions()], rules, tz, now),
            "sessions": sessions,
            "categories": [self.category_public(c) for c in self.list_categories()],
            "royalty": self.royalty_standings(),
        }
        return json_response(200, payload)

    def h_setup(self, req: Request) -> Response:
        body = req.body
        if self.get_event():
            raise ApiError(409, "already_setup", "This instance is already set up.")
        if not self.setup_key_open:
            stored = self.db.meta_get("setup_key") or ""
            supplied = normalise_key(core.clean_text(body.get("setup_key"), "setup_key", max_len=40))
            if not stored or not hmac.compare_digest(supplied, normalise_key(stored)):
                raise ApiError(403, "bad_setup_key", "Enter the setup key shown by the server.")
        name = core.clean_text(body.get("name"), "name", max_len=core.LIMITS["event_name"], required=True)
        location = core.clean_text(body.get("location"), "location", max_len=core.LIMITS["location"])
        start_date = core.clean_date(body.get("start_date"), "start_date")
        end_date = core.clean_date(body.get("end_date"), "end_date")
        days = core.event_days(start_date, end_date)
        if len(days) > 14:
            raise ApiError(400, "out_of_range", "An event can span at most 14 days")
        tz_name = core.clean_tz(body.get("tz"))
        pin = core.clean_pin(body.get("pin"))
        salt, digest = core.hash_pin(pin)
        now_iso = core.utc_now_iso(self.now())
        sessions = core.default_sessions(start_date, end_date)
        categories = core.default_categories()
        with self.db.write() as conn:
            if conn.execute("SELECT 1 FROM event").fetchone():
                raise ApiError(409, "already_setup", "This instance is already set up.")
            conn.execute(
                "INSERT INTO event (id, name, location, start_date, end_date, tz, rules_json, pin_salt, pin_hash, "
                "pin_iters, created_at, updated_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    location,
                    start_date,
                    end_date,
                    tz_name,
                    json.dumps(core.DEFAULT_RULES),
                    salt,
                    digest,
                    core.PIN_ITERATIONS,
                    now_iso,
                    now_iso,
                ),
            )
            for s in sessions:
                conn.execute(
                    "INSERT INTO sessions (label, date, grand_entry, notes, created_at) VALUES (?, ?, ?, '', ?)",
                    (s["label"], s["date"], s["grand_entry"], now_iso),
                )
            for c in categories:
                conn.execute(
                    "INSERT INTO categories (division, age_group, style, name, sort_order) VALUES (?, ?, ?, ?, ?)",
                    (c["division"], c["age_group"], c["style"], c["name"], c["sort_order"]),
                )
            conn.execute("DELETE FROM meta WHERE key = 'setup_key'")
            self.audit(conn, "setup", "event.create", name)
        return json_response(201, {"ok": True})

    def h_dancer_create(self, req: Request) -> Response:
        ev = self.require_event()
        ok, retry = self.rate.hit("post:{}".format(req.client_ip), 60, 60)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many requests, try again shortly.", retry_after=retry)
        fields = self._dancer_fields(req.body)
        dancer = self.create_dancer(fields, by="self", number=None)
        return json_response(201, {"dancer": dancer})

    def create_dancer(self, fields: dict, *, by: str, number: Optional[int]) -> dict:
        now_iso = core.utc_now_iso(self.now())
        with self.db.write() as conn:
            if not conn.execute("SELECT 1 FROM categories WHERE id = ? AND archived = 0", (fields["category_id"],)).fetchone():
                raise ApiError(400, "invalid", "That category is not available.")
            if number is None:
                number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM dancers").fetchone()[0]
            elif conn.execute("SELECT 1 FROM dancers WHERE number = ?", (number,)).fetchone():
                raise ApiError(409, "number_taken", "Contestant number {} is already assigned.".format(number))
            token = core.new_token(18)
            cur = conn.execute(
                "INSERT INTO dancers (number, first_name, last_name, category_id, affiliation, phone, token, "
                "status, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                (
                    number,
                    fields["first_name"],
                    fields["last_name"],
                    fields["category_id"],
                    fields["affiliation"],
                    fields["phone"],
                    token,
                    by,
                    now_iso,
                    now_iso,
                ),
            )
            dancer_id = cur.lastrowid
            self.audit(conn, by, "dancer.create", "#{} {}".format(number, fields["first_name"]))
        return dict(self.dancer_public(dancer_id, with_phone=True), token=token)

    def h_dancer_get(self, req: Request, dancer_id: int) -> Response:
        self.require_event()
        return json_response(200, {"dancer": self.dancer_public(dancer_id), "now": core.utc_now_iso(self.now())})

    def _dancer_by_id_with_token(self, req: Request, dancer_id: int):
        token = self.bearer(req.headers)
        if not token:
            raise ApiError(401, "unauthorized", "This pass is needed to make that change.")
        row = self.db.one("SELECT * FROM dancers WHERE id = ?", (dancer_id,))
        if not row:
            raise ApiError(404, "not_found", "No dancer with that id.")
        if not hmac.compare_digest(token, row["token"]):
            raise ApiError(403, "forbidden", "That pass does not match this registration.")
        return row

    def h_dancer_pass(self, req: Request, dancer_id: int) -> Response:
        row = self._dancer_by_id_with_token(req, dancer_id)
        dancer = self.dancer_public(dancer_id, with_phone=True)
        dancer["token"] = row["token"]
        return json_response(
            200,
            {"dancer": dancer, "points": self.ledger_entries("dancer", dancer_id, 100), "now": core.utc_now_iso(self.now())},
        )

    def h_dancer_update(self, req: Request, dancer_id: int) -> Response:
        self.require_event()
        row = self._dancer_by_id_with_token(req, dancer_id)
        body = req.body
        updates = {}
        for key in ("affiliation",):
            if key in body:
                updates[key] = core.clean_text(body[key], key, max_len=core.LIMITS[key])
        if "phone" in body:
            updates["phone"] = core.clean_phone(body["phone"])
        if "category_id" in body:
            updates["category_id"] = self._category_id(body["category_id"])
        if not updates:
            raise ApiError(400, "invalid", "Nothing to update: send category_id, affiliation or phone")
        if row["status"] != "active":
            raise ApiError(409, "withdrawn", "This registration was withdrawn; staff can restore it.")
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in updates)
            conn.execute(
                "UPDATE dancers SET {}, updated_at = ? WHERE id = ?".format(sets),
                tuple(updates.values()) + (core.utc_now_iso(self.now()), dancer_id),
            )
            self.audit(conn, "self", "dancer.update", "#{} {}".format(row["number"], ",".join(sorted(updates))))
        return json_response(200, {"dancer": self.dancer_public(dancer_id, with_phone=True)})

    def h_dancer_withdraw(self, req: Request, dancer_id: int) -> Response:
        self.require_event()
        row = self._dancer_by_id_with_token(req, dancer_id)
        if row["status"] != "active":
            raise ApiError(409, "withdrawn", "This registration was already withdrawn.")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE dancers SET status = 'withdrawn', updated_at = ? WHERE id = ?",
                (core.utc_now_iso(self.now()), dancer_id),
            )
            self.audit(conn, "self", "dancer.withdraw", "#{} {}".format(row["number"], row["first_name"]))
        return json_response(200, {"ok": True})

    def h_dancer_lookup(self, req: Request) -> Response:
        """Re-find a pass on a new device: contestant number + last 4 phone digits."""
        self.require_event()
        ok, retry = self.rate.hit("lookup:{}".format(req.client_ip), 20, 60)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many lookups, try again shortly.", retry_after=retry)
        number = core.clean_int(req.body.get("number"), "number", lo=1, hi=999999)
        last4 = core.clean_text(req.body.get("phone_last4"), "phone_last4", max_len=4)
        if not re.fullmatch(r"\d{4}", last4):
            raise ApiError(400, "invalid", "phone_last4 must be the last 4 digits of the registration phone")
        row = self.db.one(
            "SELECT * FROM dancers WHERE number = ? AND substr(phone, -4) = ? AND length(phone) >= 7",
            (number, last4),
        )
        if not row:
            raise ApiError(404, "not_found", "No registration matches that number and phone.")
        return json_response(
            200, {"dancer": dict(self.dancer_public(row["id"], with_phone=True), token=row["token"])}
        )

    def h_dancer_points(self, req: Request, dancer_id: int) -> Response:
        self.require_event()
        if not self.db.one("SELECT 1 FROM dancers WHERE id = ?", (dancer_id,)):
            raise ApiError(404, "not_found", "No dancer with that id.")
        return json_response(200, {"entries": self.ledger_entries("dancer", dancer_id, 200)})

    def h_standings(self, req: Request) -> Response:
        self.require_event()
        payload = self.standings()
        payload["now"] = core.utc_now_iso(self.now())
        return json_response(200, payload)

    def h_campsite_create(self, req: Request) -> Response:
        ev = self.require_event()
        ok, retry = self.rate.hit("post:{}".format(req.client_ip), 60, 60)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many requests, try again shortly.", retry_after=retry)
        fields = self._campsite_fields(req.body, ev)
        for key in ("lead_name", "phone", "party_size"):
            if fields[key] is None:
                raise ApiError(400, "missing", "{} is required".format(key))
        now_iso = core.utc_now_iso(self.now())
        with self.db.write() as conn:
            for _ in range(8):
                code = core.random_code(6)
                if not conn.execute("SELECT 1 FROM campsites WHERE code = ?", (code,)).fetchone():
                    break
            else:
                raise ApiError(500, "code_exhausted", "Could not allocate a campsite code")
            conn.execute(
                "INSERT INTO campsites (code, lead_name, phone, party_size, unit_type, unit_detail, power, "
                "arrival_date, notes, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'registered', ?, ?)",
                (
                    code,
                    fields["lead_name"],
                    fields["phone"],
                    fields["party_size"],
                    fields["unit_type"],
                    fields["unit_detail"],
                    int(fields["power"]),
                    fields["arrival_date"],
                    fields["notes"],
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM campsites WHERE code = ?", (code,)).fetchone()
            self.audit(conn, "self", "campsite.create", code)
        return json_response(201, {"campsite": self.campsite_public(row)})

    def _campsite_by_code(self, code: str):
        if not re.fullmatch(r"[A-Z2-9]{6}", code.upper()):
            raise ApiError(404, "not_found", "No campsite registration with that code.")
        row = self.db.one("SELECT * FROM campsites WHERE code = ?", (code.upper(),))
        if not row:
            raise ApiError(404, "not_found", "No campsite registration with that code.")
        return row

    def _code_gate(self, req: Request, family: str) -> None:
        """A campsite or vendor code alone opens its registration, so lookups
        by code are throttled per address. Generous: phones at one ground
        share addresses. Each family (camp, vendor) has its own allowance."""
        ok, retry = self.rate.hit("{}:{}".format(family, req.client_ip), 300, 60)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many requests, try again shortly.", retry_after=retry)

    def h_campsite_get(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "camp")
        return json_response(200, {"campsite": self.campsite_public(self._campsite_by_code(code))})

    def h_campsite_update(self, req: Request, code: str) -> Response:
        ev = self.require_event()
        self._code_gate(req, "camp")
        row = self._campsite_by_code(code)
        if row["status"] != "registered":
            raise ApiError(409, "bad_state", "Only a registration that is still waiting can be changed.")
        fields = self._campsite_fields(req.body, ev, current=row)
        with self.db.write() as conn:
            conn.execute(
                "UPDATE campsites SET lead_name = ?, phone = ?, party_size = ?, unit_type = ?, unit_detail = ?, "
                "power = ?, arrival_date = ?, notes = ?, updated_at = ? WHERE id = ?",
                (
                    fields["lead_name"],
                    fields["phone"],
                    fields["party_size"],
                    fields["unit_type"],
                    fields["unit_detail"],
                    int(fields["power"]),
                    fields["arrival_date"],
                    fields["notes"],
                    core.utc_now_iso(self.now()),
                    row["id"],
                ),
            )
            self.audit(conn, "self", "campsite.update", code.upper())
        return json_response(200, {"campsite": self.campsite_public(self._campsite_by_code(code))})

    def h_campsite_cancel(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "camp")
        row = self._campsite_by_code(code)
        if row["status"] != "registered":
            raise ApiError(409, "bad_state", "This registration can no longer be cancelled here; ask at the gate.")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE campsites SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (core.utc_now_iso(self.now()), row["id"]),
            )
            self.audit(conn, "self", "campsite.cancel", code.upper())
        return json_response(200, {"ok": True})

    # ------------------------------------------------------------------ #
    # Vendors (public: register, look up, change and cancel by code)
    # ------------------------------------------------------------------ #

    def h_vendor_create(self, req: Request) -> Response:
        ev = self.require_event()
        ok, retry = self.rate.hit("post:{}".format(req.client_ip), 60, 60)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many requests, try again shortly.", retry_after=retry)
        return self.create_vendor(req, ev, by="self")

    def create_vendor(self, req: Request, ev: dict, *, by: str) -> Response:
        """Register a vendor: by the vendor (`self`) or at the desk (`staff`)."""
        fields = self._vendor_fields(req.body, ev)
        for key in ("name", "contact_name", "phone", "vendor_type"):
            if fields[key] is None:
                raise ApiError(400, "missing", "{} is required".format(key))
        now_iso = core.utc_now_iso(self.now())
        with self.db.write() as conn:
            for _ in range(8):
                code = core.random_code(6)
                if not conn.execute("SELECT 1 FROM vendors WHERE code = ?", (code,)).fetchone():
                    break
            else:
                raise ApiError(500, "code_exhausted", "Could not allocate a vendor code")
            conn.execute(
                "INSERT INTO vendors (code, name, contact_name, phone, vendor_type, goods, spaces, booth_detail, "
                "power, arrival_date, notes, status, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'registered', ?, ?, ?)",
                (
                    code,
                    fields["name"],
                    fields["contact_name"],
                    fields["phone"],
                    fields["vendor_type"],
                    fields["goods"],
                    fields["spaces"],
                    fields["booth_detail"],
                    int(fields["power"]),
                    fields["arrival_date"],
                    fields["notes"],
                    by,
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM vendors WHERE code = ?", (code,)).fetchone()
            self.audit(conn, by, "vendor.create", code)
        # The desk goes straight to the record it just made, which is found by id.
        return json_response(201, {"vendor": self.vendor_public(row, with_id=by == "staff")})

    def _vendor_by_code(self, code: str):
        if not re.fullmatch(r"[A-Z2-9]{6}", code.upper()):
            raise ApiError(404, "not_found", "No vendor registration with that code.")
        row = self.db.one("SELECT * FROM vendors WHERE code = ?", (code.upper(),))
        if not row:
            raise ApiError(404, "not_found", "No vendor registration with that code.")
        return row

    def h_vendor_get(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "vendor")
        return json_response(200, {"vendor": self.vendor_public(self._vendor_by_code(code))})

    def h_vendor_update(self, req: Request, code: str) -> Response:
        ev = self.require_event()
        self._code_gate(req, "vendor")
        row = self._vendor_by_code(code)
        if row["status"] != "registered":
            raise ApiError(409, "bad_state", "Only a registration that is still waiting can be changed.")
        fields = self._vendor_fields(req.body, ev, current=row)
        with self.db.write() as conn:
            conn.execute(
                "UPDATE vendors SET name = ?, contact_name = ?, phone = ?, vendor_type = ?, goods = ?, spaces = ?, "
                "booth_detail = ?, power = ?, arrival_date = ?, notes = ?, updated_at = ? WHERE id = ?",
                (
                    fields["name"],
                    fields["contact_name"],
                    fields["phone"],
                    fields["vendor_type"],
                    fields["goods"],
                    fields["spaces"],
                    fields["booth_detail"],
                    int(fields["power"]),
                    fields["arrival_date"],
                    fields["notes"],
                    core.utc_now_iso(self.now()),
                    row["id"],
                ),
            )
            self.audit(conn, "self", "vendor.update", code.upper())
        return json_response(200, {"vendor": self.vendor_public(self._vendor_by_code(code))})

    def h_vendor_cancel(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "vendor")
        row = self._vendor_by_code(code)
        if row["status"] != "registered":
            raise ApiError(409, "bad_state", "This registration can no longer be cancelled here; ask at vendor check-in.")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE vendors SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (core.utc_now_iso(self.now()), row["id"]),
            )
            self.audit(conn, "self", "vendor.cancel", code.upper())
        return json_response(200, {"ok": True})

    # ------------------------------------------------------------------ #
    # Drum groups (public: register, look up, change and cancel by code)
    # ------------------------------------------------------------------ #

    def h_drum_group_create(self, req: Request) -> Response:
        ev = self.require_event()
        ok, retry = self.rate.hit("post:{}".format(req.client_ip), 60, 60)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many requests, try again shortly.", retry_after=retry)
        return self.create_drum_group(req, ev, by="self")

    def create_drum_group(self, req: Request, ev: dict, *, by: str) -> Response:
        """Register a drum group: by its leader (`self`) or at the desk (`staff`)."""
        fields = self._drum_group_fields(req.body)
        for key in ("name", "contact_name", "phone"):
            if fields[key] is None:
                raise ApiError(400, "missing", "{} is required".format(key))
        now_iso = core.utc_now_iso(self.now())
        with self.db.write() as conn:
            for _ in range(8):
                code = core.random_code(6)
                if not conn.execute("SELECT 1 FROM drum_groups WHERE code = ?", (code,)).fetchone():
                    break
            else:
                raise ApiError(500, "code_exhausted", "Could not allocate a drum group code")
            conn.execute(
                "INSERT INTO drum_groups (code, name, contact_name, phone, group_size, drums, notes, status, "
                "created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'registered', ?, ?, ?)",
                (
                    code,
                    fields["name"],
                    fields["contact_name"],
                    fields["phone"],
                    fields["group_size"],
                    fields["drums"],
                    fields["notes"],
                    by,
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM drum_groups WHERE code = ?", (code,)).fetchone()
            self.audit(conn, by, "drum_group.create", code)
        # The desk goes straight to the record it just made, which is found by id.
        return json_response(201, {"drum_group": self.drum_group_public(row, with_id=by == "staff", points=0)})

    def _drum_group_by_code(self, code: str):
        if not re.fullmatch(r"[A-Z2-9]{6}", code.upper()):
            raise ApiError(404, "not_found", "No drum group registration with that code.")
        row = self.db.one("SELECT * FROM drum_groups WHERE code = ?", (code.upper(),))
        if not row:
            raise ApiError(404, "not_found", "No drum group registration with that code.")
        return row

    def h_drum_group_get(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "drum")
        row = self._drum_group_by_code(code)
        points = self.points_totals("drum_group").get(row["id"], 0)
        return json_response(200, {"drum_group": self.drum_group_public(row, points=points)})

    def h_drum_group_update(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "drum")
        row = self._drum_group_by_code(code)
        if row["status"] != "registered":
            raise ApiError(409, "bad_state", "Only a registration that is still waiting can be changed.")
        fields = self._drum_group_fields(req.body, current=row)
        with self.db.write() as conn:
            conn.execute(
                "UPDATE drum_groups SET name = ?, contact_name = ?, phone = ?, group_size = ?, drums = ?, "
                "notes = ?, updated_at = ? WHERE id = ?",
                (
                    fields["name"],
                    fields["contact_name"],
                    fields["phone"],
                    fields["group_size"],
                    fields["drums"],
                    fields["notes"],
                    core.utc_now_iso(self.now()),
                    row["id"],
                ),
            )
            self.audit(conn, "self", "drum_group.update", code.upper())
        return json_response(200, {"drum_group": self.drum_group_public(self._drum_group_by_code(code))})

    def h_drum_group_cancel(self, req: Request, code: str) -> Response:
        self.require_event()
        self._code_gate(req, "drum")
        row = self._drum_group_by_code(code)
        if row["status"] != "registered":
            raise ApiError(409, "bad_state", "This registration can no longer be cancelled here; ask at drum check-in.")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE drum_groups SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (core.utc_now_iso(self.now()), row["id"]),
            )
            self.audit(conn, "self", "drum_group.cancel", code.upper())
        return json_response(200, {"ok": True})

    # ------------------------------------------------------------------ #
    # Staff handlers
    # ------------------------------------------------------------------ #

    def h_staff_login(self, req: Request) -> Response:
        ev = self.require_event()
        key = "login:{}".format(req.client_ip)
        ok, retry = self.rate.hit(key, 8, 300)
        if not ok:
            raise ApiError(429, "rate_limited", "Too many sign-in attempts. Try again in a few minutes.", retry_after=retry)
        pin = core.clean_pin(req.body.get("pin"))
        if not core.verify_pin(pin, ev["pin_salt"], ev["pin_hash"], ev["pin_iters"]):
            raise ApiError(401, "bad_pin", "That PIN is not correct.")
        self.rate.refund(key)
        token = core.new_token(32)
        with self._staff_lock:
            self.staff_sessions[token] = time.monotonic() + core.STAFF_SESSION_SECONDS
        return json_response(200, {"token": token, "expires_in": core.STAFF_SESSION_SECONDS})

    def h_staff_logout(self, req: Request) -> Response:
        token = self.require_staff(req)
        with self._staff_lock:
            self.staff_sessions.pop(token, None)
        return json_response(200, {"ok": True})

    def h_staff_summary(self, req: Request) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        rules = self.rules_of(ev)
        tz = self.tz_of(ev)
        now = self.now()
        sessions = [dict(r) for r in self.list_sessions()]
        active_id = core.pick_active_session(sessions, rules, tz, now)
        counts = {r["status"]: r["n"] for r in self.db.all("SELECT status, COUNT(*) AS n FROM dancers GROUP BY status")}
        camp = {r["status"]: r["n"] for r in self.db.all("SELECT status, COUNT(*) AS n FROM campsites GROUP BY status")}
        vend = {r["status"]: r["n"] for r in self.db.all("SELECT status, COUNT(*) AS n FROM vendors GROUP BY status")}
        drums = {r["status"]: r["n"] for r in self.db.all("SELECT status, COUNT(*) AS n FROM drum_groups GROUP BY status")}
        return json_response(
            200,
            {
                "active_session_id": active_id,
                "dancers": {
                    "active": counts.get("active", 0),
                    "withdrawn": counts.get("withdrawn", 0),
                    "checked_in": self.db.one(
                        "SELECT COUNT(*) AS n FROM checkins WHERE session_id = ?", (active_id,)
                    )["n"]
                    if active_id
                    else 0,
                },
                "campsites": {
                    "registered": camp.get("registered", 0),
                    "checked_in": camp.get("checked_in", 0),
                    "departed": camp.get("departed", 0),
                    "cancelled": camp.get("cancelled", 0),
                },
                "vendors": {
                    "registered": vend.get("registered", 0),
                    "checked_in": vend.get("checked_in", 0),
                    "departed": vend.get("departed", 0),
                    "cancelled": vend.get("cancelled", 0),
                },
                "drum_groups": {
                    "registered": drums.get("registered", 0),
                    "checked_in": drums.get("checked_in", 0),
                    "departed": drums.get("departed", 0),
                    "cancelled": drums.get("cancelled", 0),
                },
                "royalty": self.db.one("SELECT COUNT(*) AS n FROM royalty WHERE status = 'active'")["n"],
                "now": core.utc_now_iso(now),
            },
        )

    def h_staff_dancers(self, req: Request) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        session_id = None
        if req.qs("session_id"):
            session_id = self.qs_int(req.qs("session_id"), "session_id", lo=1, hi=10**9)
            if not self.db.one("SELECT 1 FROM sessions WHERE id = ?", (session_id,)):
                raise ApiError(404, "not_found", "No session with that id.")
        status = req.qs("status")
        if status and status not in core.DANCER_STATUSES:
            raise ApiError(400, "invalid", "status must be active or withdrawn")
        q = core.clean_text(req.qs("q", ""), "q", max_len=60).casefold()
        checked = (
            {r["dancer_id"] for r in self.db.all("SELECT dancer_id FROM checkins WHERE session_id = ?", (session_id,))}
            if session_id
            else set()
        )
        out = []
        for d in self.list_dancers(status=status):
            if q:
                hay = "{} {} {} {}".format(d["number"], d["first_name"], d["last_name"], d["category_name"]).casefold()
                if q not in hay:
                    continue
            out.append(
                {
                    "id": d["id"],
                    "number": d["number"],
                    "name": "{} {}".format(d["first_name"], d["last_name"]),
                    "category": d["category_name"],
                    "status": d["status"],
                    "phone": d["phone"],
                    "affiliation": d["affiliation"],
                    "checked_in": d["id"] in checked,
                }
            )
        return json_response(200, {"dancers": out, "session_id": session_id})

    def h_staff_dancer_create(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        number = core.clean_int(req.body.get("number"), "number", lo=1, hi=999999, required=False)
        fields = self._dancer_fields(req.body)
        dancer = self.create_dancer(fields, by="staff", number=number)
        return json_response(201, {"dancer": dancer})

    def h_staff_dancer_update(self, req: Request, dancer_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM dancers WHERE id = ?", (dancer_id,))
        if not row:
            raise ApiError(404, "not_found", "No dancer with that id.")
        body = req.body
        updates = {}
        if "category_id" in body:
            updates["category_id"] = self._category_id(body["category_id"])
        for key in ("first_name", "last_name"):
            if key in body:
                updates[key] = core.clean_text(body[key], key, max_len=core.LIMITS["name"], required=True)
        for key in ("affiliation",):
            if key in body:
                updates[key] = core.clean_text(body[key], key, max_len=core.LIMITS[key])
        if "phone" in body:
            updates["phone"] = core.clean_phone(body["phone"])
        if "status" in body:
            updates["status"] = core.clean_choice(body["status"], "status", core.DANCER_STATUSES)
        if not updates:
            raise ApiError(400, "invalid", "Nothing to update")
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in updates)
            conn.execute(
                "UPDATE dancers SET {}, updated_at = ? WHERE id = ?".format(sets),
                tuple(updates.values()) + (core.utc_now_iso(self.now()), dancer_id),
            )
            self.audit(conn, "staff", "dancer.update", "#{} {}".format(row["number"], ",".join(sorted(updates))))
        return json_response(200, {"dancer": self.dancer_public(dancer_id, with_phone=True)})

    def h_staff_dancer_get(self, req: Request, dancer_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        return json_response(
            200,
            {
                "dancer": self.dancer_public(dancer_id, with_phone=True),
                "points": self.ledger_entries("dancer", dancer_id, 100),
            },
        )

    def h_staff_checkin(self, req: Request) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        body = req.body
        dancer_id = core.clean_int(body.get("dancer_id"), "dancer_id", lo=1, hi=10**9)
        session_id = core.clean_int(body.get("session_id"), "session_id", lo=1, hi=10**9)
        force = core.clean_bool(body.get("force"), "force")
        rules = self.rules_of(ev)
        tz = self.tz_of(ev)
        now = self.now()
        now_iso = core.utc_now_iso(now)
        with self.db.write() as conn:
            dancer = conn.execute("SELECT * FROM dancers WHERE id = ?", (dancer_id,)).fetchone()
            if not dancer:
                raise ApiError(404, "not_found", "No dancer with that id.")
            if dancer["status"] != "active":
                raise ApiError(409, "withdrawn", "#{} withdrew; restore the registration first.".format(dancer["number"]))
            session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not session or session["archived"]:
                raise ApiError(404, "not_found", "No session with that id.")
            existing = conn.execute(
                "SELECT checked_at FROM checkins WHERE dancer_id = ? AND session_id = ?", (dancer_id, session_id)
            ).fetchone()
            if existing:
                raise ApiError(
                    409,
                    "already_checked_in",
                    "Already checked in at {}.".format(existing["checked_at"]),
                    checked_at=existing["checked_at"],
                )
            times = core.session_times(dict(session), rules, tz)
            status = core.session_status(dict(session), rules, tz, now)
            if status in ("upcoming", "closed") and not force:
                raise ApiError(
                    409,
                    "outside_window",
                    "Check-in for {} {} is {}.".format(
                        session["label"], session["grand_entry"],
                        "not open yet" if status == "upcoming" else "closed",
                    ),
                    session_status=status,
                    opens_at=core.utc_now_iso(times["opens"]),
                    closes_at=core.utc_now_iso(times["closes"]),
                )
            points = int(rules["checkin"])
            ledger_id = None
            if points > 0:
                cur = conn.execute(
                    "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, created_at, created_by) "
                    "VALUES ('dancer', ?, ?, ?, 'checkin', 'Checked in', ?, 'staff')",
                    (dancer_id, session_id, points, now_iso),
                )
                ledger_id = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO checkins (dancer_id, session_id, checked_at, forced, ledger_id) VALUES (?, ?, ?, ?, ?)",
                (dancer_id, session_id, now_iso, int(force), ledger_id),
            )
            checkin_id = cur.lastrowid
            self.audit(
                conn,
                "staff",
                "checkin",
                "#{} session={}{}".format(dancer["number"], session_id, " forced" if force else ""),
            )
        return json_response(
            201,
            {
                "checkin": {"id": checkin_id, "dancer_id": dancer_id, "session_id": session_id, "checked_at": now_iso, "forced": force},
                "points_awarded": points,
                "dancer": self.dancer_public(dancer_id),
            },
        )

    def h_staff_checkins_list(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        session_id = self.qs_int(req.qs("session_id"), "session_id", lo=1, hi=10**9)
        if session_id is None:
            raise ApiError(400, "missing", "session_id is required")
        if not self.db.one("SELECT 1 FROM sessions WHERE id = ?", (session_id,)):
            raise ApiError(404, "not_found", "No session with that id.")
        rows = self.db.all(
            "SELECT c.id, c.dancer_id, c.checked_at, c.forced, d.number, d.first_name, d.last_name, k.name AS category "
            "FROM checkins c JOIN dancers d ON d.id = c.dancer_id JOIN categories k ON k.id = d.category_id "
            "WHERE c.session_id = ? ORDER BY c.checked_at DESC, c.id DESC LIMIT 100",
            (session_id,),
        )
        return json_response(
            200,
            {
                "checkins": [
                    dict(r, name="{} {}".format(r["first_name"], r["last_name"]), forced=bool(r["forced"]))
                    for r in rows
                ]
            },
        )

    def h_staff_checkin_undo(self, req: Request, dancer_id: int, session_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        reversed_points = 0
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM checkins WHERE dancer_id = ? AND session_id = ?", (dancer_id, session_id)
            ).fetchone()
            if not row:
                raise ApiError(404, "not_found", "That dancer is not checked in for this session.")
            if row["ledger_id"]:
                entry = conn.execute("SELECT * FROM ledger WHERE id = ?", (row["ledger_id"],)).fetchone()
                already = conn.execute(
                    "SELECT 1 FROM ledger WHERE reverses_id = ?", (row["ledger_id"],)
                ).fetchone()
                if entry and not already:
                    conn.execute(
                        "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, reverses_id, "
                        "created_at, created_by) VALUES ('dancer', ?, ?, ?, 'manual', ?, ?, ?, 'staff')",
                        (
                            dancer_id,
                            session_id,
                            -int(entry["points"]),
                            "Check-in undone (reverses entry #{})".format(entry["id"]),
                            entry["id"],
                            core.utc_now_iso(self.now()),
                        ),
                    )
                    reversed_points = -int(entry["points"])
            conn.execute("DELETE FROM checkins WHERE id = ?", (row["id"],))
            self.audit(conn, "staff", "checkin.undo", "dancer={} session={}".format(dancer_id, session_id))
        return json_response(200, {"ok": True, "points_reversed": reversed_points})

    def h_staff_points_create(self, req: Request) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        rules = self.rules_of(ev)
        body = req.body
        subject_type = core.clean_choice(body.get("subject_type"), "subject_type", core.POINTS_SUBJECTS)
        subject_id = core.clean_int(body.get("subject_id"), "subject_id", lo=1, hi=10**9)
        # A placement is recorded by place number so the points always come
        # from the event rules, never from what somebody typed.
        place = core.clean_int(body.get("place"), "place", lo=1, hi=10, required=False)
        reason = core.clean_choice(
            body.get("reason") if place is None else "place", "reason", core.POINTS_REASONS[subject_type]
        )
        if reason == "checkin":
            raise ApiError(400, "invalid", "Check-in points are awarded at the check-in desk.")
        note = core.clean_text(body.get("note"), "note", max_len=core.LIMITS["points_note"])
        if place is not None:
            points = core.points_for_place(rules, place)
            if points == 0:
                raise ApiError(400, "invalid", "No points are configured for place {}".format(place))
            if not note:
                note = "{} place".format(core.ordinal(place))
        else:
            points = core.clean_int(body.get("points"), "points", lo=-1000, hi=1000)
            if points == 0:
                raise ApiError(400, "invalid", "points must not be zero")
        session_id = core.clean_int(body.get("session_id"), "session_id", lo=1, hi=10**9, required=False)
        if reason == "place" and session_id is None:
            raise ApiError(400, "missing", "session_id is required for a placement")
        now_iso = core.utc_now_iso(self.now())
        with self.db.write() as conn:
            if subject_type == "dancer":
                subject = conn.execute("SELECT * FROM dancers WHERE id = ?", (subject_id,)).fetchone()
                label = "#{} {}".format(subject["number"], subject["first_name"]) if subject else ""
            elif subject_type == "drum_group":
                subject = conn.execute("SELECT * FROM drum_groups WHERE id = ?", (subject_id,)).fetchone()
                label = "{} {}".format(subject["code"], subject["name"]) if subject else ""
            else:
                subject = conn.execute("SELECT * FROM royalty WHERE id = ?", (subject_id,)).fetchone()
                label = subject["name"] if subject else ""
            if not subject:
                raise ApiError(404, "not_found", "No {} with that id.".format(subject_type))
            if subject_type == "drum_group":
                # A group has no withdrawn state: a cancelled registration is
                # the one that must not earn anything.
                if subject["status"] == "cancelled":
                    raise ApiError(409, "bad_state", "{} is cancelled.".format(label))
            elif subject["status"] != "active":
                raise ApiError(409, "withdrawn", "{} is withdrawn.".format(label))
            if session_id is not None:
                session = conn.execute("SELECT 1 FROM sessions WHERE id = ? AND archived = 0", (session_id,)).fetchone()
                if not session:
                    raise ApiError(400, "invalid", "That session is not available.")
                if reason == "place":
                    dup = conn.execute(
                        "SELECT 1 FROM ledger WHERE subject_type = ? AND subject_id = ? AND session_id = ? "
                        "AND reason = 'place' AND reverses_id IS NULL "
                        "AND NOT EXISTS (SELECT 1 FROM ledger r WHERE r.reverses_id = ledger.id)",
                        (subject_type, subject_id, session_id),
                    ).fetchone()
                    if dup:
                        raise ApiError(409, "duplicate_place", "A placement is already recorded for this session; reverse it first.")
            cur = conn.execute(
                "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, created_at, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'staff')",
                (subject_type, subject_id, session_id, points, reason, note, now_iso),
            )
            entry_id = cur.lastrowid
            self.audit(conn, "staff", "points", "{}={} {} {}pts{}".format(subject_type, subject_id, reason, points, " #" + note if note else ""))
            entry = conn.execute(
                "SELECT l.*, s.label AS session_label, s.date AS session_date, s.grand_entry AS session_time, 0 AS reversed "
                "FROM ledger l LEFT JOIN sessions s ON s.id = l.session_id WHERE l.id = ?",
                (entry_id,),
            ).fetchone()
        return json_response(201, {"entry": self.ledger_public(entry), "subject": label})

    def h_staff_points_void(self, req: Request, entry_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM ledger WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                raise ApiError(404, "not_found", "No points entry with that id.")
            if row["reverses_id"] is not None:
                raise ApiError(409, "is_reversal", "A reversal cannot be reversed; reverse the entry it cancels.")
            if conn.execute("SELECT 1 FROM ledger WHERE reverses_id = ?", (entry_id,)).fetchone():
                raise ApiError(409, "already_reversed", "This entry was already reversed.")
            conn.execute(
                "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, reverses_id, created_at, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'staff')",
                (
                    row["subject_type"],
                    row["subject_id"],
                    row["session_id"],
                    -int(row["points"]),
                    "manual",
                    "Reverses entry #{}{}".format(entry_id, " (" + row["note"] + ")" if row["note"] else ""),
                    entry_id,
                    core.utc_now_iso(self.now()),
                ),
            )
            self.audit(conn, "staff", "points.reverse", "entry=#{} subject={}:{}".format(entry_id, row["subject_type"], row["subject_id"]))
        return json_response(200, {"ok": True})

    def h_staff_points_list(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        subject_type = core.clean_choice(req.qs("subject_type"), "subject_type", core.POINTS_SUBJECTS)
        subject_id = self.qs_int(req.qs("subject_id"), "subject_id", lo=1, hi=10**9)
        limit = self.qs_int(req.qs("limit"), "limit", lo=1, hi=500, default=100)
        return json_response(200, {"entries": self.ledger_entries(subject_type, subject_id, limit)})

    def h_staff_campsites(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        status = req.qs("status")
        if status and status not in core.CAMP_STATUS:
            raise ApiError(400, "invalid", "Unknown status filter")
        q = core.clean_text(req.qs("q", ""), "q", max_len=60).casefold()
        sql = "SELECT * FROM campsites"
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY CASE status WHEN 'registered' THEN 0 WHEN 'checked_in' THEN 1 WHEN 'departed' THEN 2 ELSE 3 END, arrival_date, created_at"
        rows = []
        for r in self.db.all(sql, params):
            if q:
                hay = "{} {} {} {}".format(r["code"], r["lead_name"], r["spot"], r["unit_type"]).casefold()
                if q not in hay:
                    continue
            rows.append(self.campsite_public(r, with_id=True))
        return json_response(200, {"campsites": rows})

    def h_staff_campsite_update(self, req: Request, campsite_id: int) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        row = self.db.one("SELECT * FROM campsites WHERE id = ?", (campsite_id,))
        if not row:
            raise ApiError(404, "not_found", "No campsite registration with that id.")
        if row["status"] == "cancelled":
            raise ApiError(409, "bad_state", "Reopen a cancelled registration before editing it.")
        body = req.body
        updates = {}
        if "spot" in body:
            updates["spot"] = core.clean_text(body["spot"], "spot", max_len=core.LIMITS["spot"])
        if any(k in body for k in ("lead_name", "phone", "party_size", "unit_type", "unit_detail", "power", "arrival_date", "notes")):
            fields = self._campsite_fields(body, ev, current=row)
            updates.update({k: fields[k] for k in fields})
            updates["power"] = int(updates["power"])
        if not updates:
            raise ApiError(400, "invalid", "Nothing to update")
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in updates)
            conn.execute(
                "UPDATE campsites SET {}, updated_at = ? WHERE id = ?".format(sets),
                tuple(updates.values()) + (core.utc_now_iso(self.now()), campsite_id),
            )
            self.audit(conn, "staff", "campsite.update", "{} {}".format(row["code"], ",".join(sorted(updates))))
        return json_response(
            200, {"campsite": self.campsite_public(self.db.one("SELECT * FROM campsites WHERE id = ?", (campsite_id,)), with_id=True)}
        )

    def h_staff_campsite_transition(self, req: Request, campsite_id: int, action: str) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM campsites WHERE id = ?", (campsite_id,))
        if not row:
            raise ApiError(404, "not_found", "No campsite registration with that id.")
        # States a registration must be in before each action is allowed.
        allowed = {
            "checkin": ("registered",),
            "checkout": ("checked_in",),
            "cancel": ("registered",),
            "reopen": ("departed", "cancelled"),
        }[action]
        if row["status"] not in allowed:
            state = row["status"].replace("_", " ")
            if action == "checkin":
                message = "This registration is {} and is not waiting for check-in.".format(state)
            else:
                label = {"checkout": "checked out", "cancel": "cancelled", "reopen": "reopened"}[action]
                message = "This registration is {} and cannot be {} now.".format(state, label)
            raise ApiError(409, "bad_state", message)
        target = {"checkin": "checked_in", "checkout": "departed", "cancel": "cancelled", "reopen": "registered"}[action]
        now_iso = core.utc_now_iso(self.now())
        spot = row["spot"]
        with self.db.write() as conn:
            if action == "checkin":
                if "spot" in req.body:
                    spot = core.clean_text(req.body["spot"], "spot", max_len=core.LIMITS["spot"])
                conn.execute(
                    "UPDATE campsites SET status = 'checked_in', spot = ?, checked_in_at = ?, checked_out_at = NULL, updated_at = ? WHERE id = ?",
                    (spot, now_iso, now_iso, campsite_id),
                )
            elif action == "checkout":
                conn.execute(
                    "UPDATE campsites SET status = 'departed', checked_out_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, campsite_id),
                )
            elif action == "cancel":
                conn.execute(
                    "UPDATE campsites SET status = 'cancelled', updated_at = ? WHERE id = ?", (now_iso, campsite_id)
                )
            else:
                conn.execute(
                    "UPDATE campsites SET status = 'registered', checked_in_at = NULL, checked_out_at = NULL, updated_at = ? WHERE id = ?",
                    (now_iso, campsite_id),
                )
            self.audit(conn, "staff", "campsite." + action, row["code"])
        return json_response(
            200,
            {"campsite": self.campsite_public(self.db.one("SELECT * FROM campsites WHERE id = ?", (campsite_id,)), with_id=True)},
        )

    def h_staff_vendors(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        status = req.qs("status")
        if status and status not in core.VENDOR_STATUS:
            raise ApiError(400, "invalid", "Unknown status filter")
        q = core.clean_text(req.qs("q", ""), "q", max_len=60).casefold()
        sql = "SELECT * FROM vendors"
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY CASE status WHEN 'registered' THEN 0 WHEN 'checked_in' THEN 1 WHEN 'departed' THEN 2 ELSE 3 END, arrival_date, name, created_at"
        rows = []
        for r in self.db.all(sql, params):
            if q:
                hay = "{} {} {} {} {} {}".format(
                    r["code"], r["name"], r["contact_name"], r["booth"], r["vendor_type"], r["goods"]
                ).casefold()
                if q not in hay:
                    continue
            rows.append(self.vendor_public(r, with_id=True))
        return json_response(200, {"vendors": rows})

    def h_staff_vendor_get(self, req: Request, vendor_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM vendors WHERE id = ?", (vendor_id,))
        if not row:
            raise ApiError(404, "not_found", "No vendor registration with that id.")
        return json_response(200, {"vendor": self.vendor_public(row, with_id=True)})

    def h_staff_vendor_create(self, req: Request) -> Response:
        self.require_staff(req)
        return self.create_vendor(req, self.require_event(), by="staff")

    def h_staff_vendor_update(self, req: Request, vendor_id: int) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        row = self.db.one("SELECT * FROM vendors WHERE id = ?", (vendor_id,))
        if not row:
            raise ApiError(404, "not_found", "No vendor registration with that id.")
        if row["status"] == "cancelled":
            raise ApiError(409, "bad_state", "Reopen a cancelled registration before editing it.")
        body = req.body
        updates = {}
        if "booth" in body:
            updates["booth"] = core.clean_text(body["booth"], "booth", max_len=core.LIMITS["booth"])
        if any(k in body for k in ("name", "contact_name", "phone", "vendor_type", "goods", "spaces", "booth_detail", "power", "arrival_date", "notes")):
            fields = self._vendor_fields(body, ev, current=row)
            updates.update({k: fields[k] for k in fields})
            updates["power"] = int(updates["power"])
        if not updates:
            raise ApiError(400, "invalid", "Nothing to update")
        # The audit line names the fields whose stored value this edit changes.
        changed = sorted(k for k in updates if updates[k] != row[k])
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in updates)
            conn.execute(
                "UPDATE vendors SET {}, updated_at = ? WHERE id = ?".format(sets),
                tuple(updates.values()) + (core.utc_now_iso(self.now()), vendor_id),
            )
            detail = ",".join(changed) if changed else "no change"
            self.audit(conn, "staff", "vendor.update", "{} {}".format(row["code"], detail))
        return json_response(
            200, {"vendor": self.vendor_public(self.db.one("SELECT * FROM vendors WHERE id = ?", (vendor_id,)), with_id=True)}
        )

    def h_staff_vendor_transition(self, req: Request, vendor_id: int, action: str) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM vendors WHERE id = ?", (vendor_id,))
        if not row:
            raise ApiError(404, "not_found", "No vendor registration with that id.")
        # States a registration must be in before each action is allowed.
        allowed = {
            "checkin": ("registered",),
            "checkout": ("checked_in",),
            "cancel": ("registered",),
            "reopen": ("departed", "cancelled"),
        }[action]
        if row["status"] not in allowed:
            state = row["status"].replace("_", " ")
            if action == "checkin":
                message = "This vendor is {} and is not waiting for check-in.".format(state)
            else:
                label = {"checkout": "checked out", "cancel": "cancelled", "reopen": "reopened"}[action]
                message = "This vendor is {} and cannot be {} now.".format(state, label)
            raise ApiError(409, "bad_state", message)
        now_iso = core.utc_now_iso(self.now())
        booth = row["booth"]
        with self.db.write() as conn:
            if action == "checkin":
                if "booth" in req.body:
                    booth = core.clean_text(req.body["booth"], "booth", max_len=core.LIMITS["booth"])
                conn.execute(
                    "UPDATE vendors SET status = 'checked_in', booth = ?, checked_in_at = ?, checked_out_at = NULL, updated_at = ? WHERE id = ?",
                    (booth, now_iso, now_iso, vendor_id),
                )
            elif action == "checkout":
                conn.execute(
                    "UPDATE vendors SET status = 'departed', checked_out_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, vendor_id),
                )
            elif action == "cancel":
                conn.execute(
                    "UPDATE vendors SET status = 'cancelled', updated_at = ? WHERE id = ?", (now_iso, vendor_id)
                )
            else:
                conn.execute(
                    "UPDATE vendors SET status = 'registered', checked_in_at = NULL, checked_out_at = NULL, updated_at = ? WHERE id = ?",
                    (now_iso, vendor_id),
                )
            self.audit(conn, "staff", "vendor." + action, row["code"])
        return json_response(
            200,
            {"vendor": self.vendor_public(self.db.one("SELECT * FROM vendors WHERE id = ?", (vendor_id,)), with_id=True)},
        )

    # ------------------------------------------------------------------ #
    # Drum groups at the desk
    # ------------------------------------------------------------------ #

    def h_staff_drum_groups(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        status = req.qs("status")
        if status and status not in core.DRUM_GROUP_STATUS:
            raise ApiError(400, "invalid", "Unknown status filter")
        q = core.clean_text(req.qs("q", ""), "q", max_len=60).casefold()
        sql = "SELECT * FROM drum_groups"
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY CASE status WHEN 'registered' THEN 0 WHEN 'checked_in' THEN 1 WHEN 'departed' THEN 2 ELSE 3 END, name, created_at"
        totals = self.points_totals("drum_group")
        checkin_counts = {
            r["drum_group_id"]: r["n"]
            for r in self.db.all("SELECT drum_group_id, COUNT(*) AS n FROM drum_checkins GROUP BY drum_group_id")
        }
        rows = []
        for r in self.db.all(sql, params):
            if q:
                hay = "{} {} {} {} {}".format(
                    r["code"], r["name"], r["contact_name"], r["drum"], r["notes"]
                ).casefold()
                if q not in hay:
                    continue
            item = self.drum_group_public(r, with_id=True, points=totals.get(r["id"], 0))
            item["checkins"] = checkin_counts.get(r["id"], 0)
            rows.append(item)
        return json_response(200, {"drum_groups": rows})

    def h_staff_drum_group_get(self, req: Request, drum_group_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,))
        if not row:
            raise ApiError(404, "not_found", "No drum group registration with that id.")
        return json_response(
            200,
            {
                "drum_group": self.drum_group_staff(row),
                "points": self.ledger_entries("drum_group", drum_group_id, 100),
            },
        )

    def h_staff_drum_group_create(self, req: Request) -> Response:
        self.require_staff(req)
        return self.create_drum_group(req, self.require_event(), by="staff")

    def h_staff_drum_group_update(self, req: Request, drum_group_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,))
        if not row:
            raise ApiError(404, "not_found", "No drum group registration with that id.")
        if row["status"] == "cancelled":
            raise ApiError(409, "bad_state", "Reopen a cancelled registration before editing it.")
        body = req.body
        updates = {}
        if "drum" in body:
            updates["drum"] = core.clean_text(body["drum"], "drum", max_len=core.LIMITS["drum"])
        if any(k in body for k in ("name", "contact_name", "phone", "group_size", "drums", "notes")):
            fields = self._drum_group_fields(body, current=row)
            updates.update(fields)
        if not updates:
            raise ApiError(400, "invalid", "Nothing to update")
        # The audit line names the fields whose stored value this edit changes.
        changed = sorted(k for k in updates if updates[k] != row[k])
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in updates)
            conn.execute(
                "UPDATE drum_groups SET {}, updated_at = ? WHERE id = ?".format(sets),
                tuple(updates.values()) + (core.utc_now_iso(self.now()), drum_group_id),
            )
            detail = ",".join(changed) if changed else "no change"
            self.audit(conn, "staff", "drum_group.update", "{} {}".format(row["code"], detail))
        row = self.db.one("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,))
        return json_response(200, {"drum_group": self.drum_group_staff(row)})

    def h_staff_drum_group_checkin(self, req: Request, drum_group_id: int) -> Response:
        """Check one drum group in for a Grand Entry and award the check-in points.

        The group is checked in whole: one row per group per session, and the
        points entry is the same one a dancer's check-in writes, so the staff
        points view and the ledger read it the same way.
        """
        self.require_staff(req)
        ev = self.require_event()
        rules = self.rules_of(ev)
        body = req.body
        drum = None
        if "drum" in body:
            drum = core.clean_text(body["drum"], "drum", max_len=core.LIMITS["drum"])
        now = self.now()
        now_iso = core.utc_now_iso(now)
        with self.db.write() as conn:
            group = conn.execute("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,)).fetchone()
            if not group:
                raise ApiError(404, "not_found", "No drum group registration with that id.")
            if group["status"] in ("departed", "cancelled"):
                raise ApiError(
                    409,
                    "bad_state",
                    "This drum group is {}; reopen the registration first.".format(group["status"]),
                )
            session_id = core.clean_int(body.get("session_id"), "session_id", lo=1, hi=10**9, required=False)
            if session_id is None:
                session_id = core.pick_active_session(
                    [dict(r) for r in self.list_sessions()], rules, self.tz_of(ev), now
                )
            if session_id is None:
                raise ApiError(409, "no_session", "No Grand Entry session to check this drum group in for.")
            session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not session or session["archived"]:
                raise ApiError(404, "not_found", "No session with that id.")
            existing = conn.execute(
                "SELECT checked_at FROM drum_checkins WHERE drum_group_id = ? AND session_id = ?",
                (drum_group_id, session_id),
            ).fetchone()
            if existing:
                raise ApiError(
                    409,
                    "already_checked_in",
                    "Already checked in at {}.".format(existing["checked_at"]),
                    checked_at=existing["checked_at"],
                )
            points = int(rules["checkin"])
            ledger_id = None
            if points > 0:
                cur = conn.execute(
                    "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, created_at, created_by) "
                    "VALUES ('drum_group', ?, ?, ?, 'checkin', 'Checked in', ?, 'staff')",
                    (drum_group_id, session_id, points, now_iso),
                )
                ledger_id = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO drum_checkins (drum_group_id, session_id, checked_at, ledger_id) VALUES (?, ?, ?, ?)",
                (drum_group_id, session_id, now_iso, ledger_id),
            )
            checkin_id = cur.lastrowid
            conn.execute(
                "UPDATE drum_groups SET status = 'checked_in', drum = ?, checked_in_at = ?, checked_out_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (group["drum"] if drum is None else drum, now_iso, now_iso, drum_group_id),
            )
            self.audit(conn, "staff", "drum_group.checkin", "{} session={}".format(group["code"], session_id))
        row = self.db.one("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,))
        return json_response(
            201,
            {
                "checkin": {
                    "id": checkin_id,
                    "drum_group_id": drum_group_id,
                    "session_id": session_id,
                    "checked_at": now_iso,
                    "session": {
                        "id": session_id,
                        "label": session["label"],
                        "date": session["date"],
                        "grand_entry": session["grand_entry"],
                    },
                },
                "points_awarded": points,
                "drum_group": self.drum_group_staff(row),
            },
        )

    def h_staff_drum_group_transition(self, req: Request, drum_group_id: int, action: str) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,))
        if not row:
            raise ApiError(404, "not_found", "No drum group registration with that id.")
        # Check-in is its own handler (it takes a session and awards points);
        # these are the states a group must be in before each of the rest.
        allowed = {
            "checkout": ("checked_in",),
            "cancel": ("registered",),
            "reopen": ("departed", "cancelled"),
        }[action]
        if row["status"] not in allowed:
            state = row["status"].replace("_", " ")
            label = {"checkout": "checked out", "cancel": "cancelled", "reopen": "reopened"}[action]
            raise ApiError(409, "bad_state", "This drum group is {} and cannot be {} now.".format(state, label))
        now_iso = core.utc_now_iso(self.now())
        with self.db.write() as conn:
            if action == "checkout":
                conn.execute(
                    "UPDATE drum_groups SET status = 'departed', checked_out_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, drum_group_id),
                )
            elif action == "cancel":
                conn.execute(
                    "UPDATE drum_groups SET status = 'cancelled', updated_at = ? WHERE id = ?", (now_iso, drum_group_id)
                )
            else:
                conn.execute(
                    "UPDATE drum_groups SET status = 'registered', checked_in_at = NULL, checked_out_at = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (now_iso, drum_group_id),
                )
            self.audit(conn, "staff", "drum_group." + action, row["code"])
        row = self.db.one("SELECT * FROM drum_groups WHERE id = ?", (drum_group_id,))
        return json_response(200, {"drum_group": self.drum_group_staff(row)})

    def h_staff_drum_group_checkin_undo(self, req: Request, drum_group_id: int, session_id: int) -> Response:
        """Undo one Grand Entry check-in: the points it earned are reversed, not deleted."""
        self.require_staff(req)
        self.require_event()
        reversed_points = 0
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM drum_checkins WHERE drum_group_id = ? AND session_id = ?", (drum_group_id, session_id)
            ).fetchone()
            if not row:
                raise ApiError(404, "not_found", "That drum group is not checked in for this session.")
            if row["ledger_id"]:
                entry = conn.execute("SELECT * FROM ledger WHERE id = ?", (row["ledger_id"],)).fetchone()
                already = conn.execute("SELECT 1 FROM ledger WHERE reverses_id = ?", (row["ledger_id"],)).fetchone()
                if entry and not already:
                    conn.execute(
                        "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, reverses_id, "
                        "created_at, created_by) VALUES ('drum_group', ?, ?, ?, 'manual', ?, ?, ?, 'staff')",
                        (
                            drum_group_id,
                            session_id,
                            -int(entry["points"]),
                            "Check-in undone (reverses entry #{})".format(entry["id"]),
                            entry["id"],
                            core.utc_now_iso(self.now()),
                        ),
                    )
                    reversed_points = -int(entry["points"])
            conn.execute("DELETE FROM drum_checkins WHERE id = ?", (row["id"],))
            left = conn.execute(
                "SELECT COUNT(*) AS n FROM drum_checkins WHERE drum_group_id = ?", (drum_group_id,)
            ).fetchone()["n"]
            if not left:
                # No Grand Entry left on the record: the group is waiting again.
                conn.execute(
                    "UPDATE drum_groups SET status = 'registered', checked_in_at = NULL, updated_at = ? "
                    "WHERE id = ? AND status = 'checked_in'",
                    (core.utc_now_iso(self.now()), drum_group_id),
                )
            self.audit(conn, "staff", "drum_group.checkin_undo", "group={} session={}".format(drum_group_id, session_id))
        return json_response(200, {"ok": True, "points_reversed": reversed_points})

    def h_staff_royalty_list(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        totals = self.points_totals("royalty")
        ranks = {r["id"]: r["rank"] for r in self.royalty_standings()}
        rows = []
        for r in self.db.all("SELECT * FROM royalty ORDER BY id"):
            item = self.royalty_public(r, totals)
            item["rank"] = ranks.get(r["id"])
            rows.append(item)
        return json_response(200, {"royalty": rows})

    def h_staff_royalty_create(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        fields = self._royalty_fields(req.body)
        if not fields["name"]:
            raise ApiError(400, "missing", "name is required")
        with self.db.write() as conn:
            cur = conn.execute(
                "INSERT INTO royalty (number, name, title, division, notes, status, created_at) VALUES (?, ?, ?, ?, '', 'active', ?)",
                (fields["number"], fields["name"], fields["title"], fields["division"], core.utc_now_iso(self.now())),
            )
            self.audit(conn, "staff", "royalty.create", fields["name"])
            royalty_id = cur.lastrowid
        return json_response(200, {"royalty": self.royalty_public(self.db.one("SELECT * FROM royalty WHERE id = ?", (royalty_id,)))})

    def h_staff_royalty_update(self, req: Request, royalty_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM royalty WHERE id = ?", (royalty_id,))
        if not row:
            raise ApiError(404, "not_found", "No royalty candidate with that id.")
        body = req.body
        updates = self._royalty_fields(body, current=row)
        updates = {k: v for k, v in updates.items() if k in body}
        if "notes" in body:
            updates["notes"] = core.clean_text(body["notes"], "notes", max_len=core.LIMITS["dancer_notes"])
        if "status" in body:
            updates["status"] = core.clean_choice(body["status"], "status", ("active", "withdrawn"))
        if not updates:
            raise ApiError(400, "invalid", "Nothing to update")
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in updates)
            conn.execute("UPDATE royalty SET {} WHERE id = ?".format(sets), tuple(updates.values()) + (royalty_id,))
            self.audit(conn, "staff", "royalty.update", "{} {}".format(row["name"], ",".join(sorted(updates))))
        return json_response(200, {"royalty": self.royalty_public(self.db.one("SELECT * FROM royalty WHERE id = ?", (royalty_id,)))})

    def h_staff_event_get(self, req: Request) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        return json_response(200, {"event": self.event_admin(ev), "sessions": [dict(r) for r in self.list_sessions(include_archived=True)], "categories": [self.category_public(c) for c in self.list_categories(include_archived=True)]})

    @staticmethod
    def event_admin(ev: dict) -> dict:
        return {
            "name": ev["name"],
            "location": ev["location"],
            "start_date": ev["start_date"],
            "end_date": ev["end_date"],
            "tz": ev["tz"],
            "rules": json.loads(ev["rules_json"]),
        }

    def h_staff_event_update(self, req: Request) -> Response:
        self.require_staff(req)
        ev = self.require_event()
        body = req.body
        current = self.event_admin(ev)
        fields = {}
        for key, limit in (("name", core.LIMITS["event_name"]), ("location", core.LIMITS["location"])):
            if key in body:
                fields[key] = core.clean_text(body[key], key, max_len=limit, required=(key == "name"))
        for key in ("start_date", "end_date"):
            if key in body:
                fields[key] = core.clean_date(body[key], key)
        if fields:
            days = core.event_days(fields.get("start_date", current["start_date"]), fields.get("end_date", current["end_date"]))
            if len(days) > 14:
                raise ApiError(400, "out_of_range", "An event can span at most 14 days")
        if "tz" in body:
            fields["tz"] = core.clean_tz(body["tz"])
        if "rules" in body:
            fields["rules_json"] = json.dumps(core.clean_rules(body["rules"]))
        if not fields:
            raise ApiError(400, "invalid", "Nothing to update")
        with self.db.write() as conn:
            sets = ", ".join("{} = ?".format(k) for k in fields)
            conn.execute(
                "UPDATE event SET {}, updated_at = ? WHERE id = 1".format(sets),
                tuple(fields.values()) + (core.utc_now_iso(self.now()),),
            )
            self.audit(conn, "staff", "event.update", ",".join(sorted(fields)))
        return json_response(200, {"event": self.event_admin(self.require_event())})

    def h_staff_event_pin(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        pin = core.clean_pin(req.body.get("pin"))
        salt, digest = core.hash_pin(pin)
        with self.db.write() as conn:
            conn.execute(
                "UPDATE event SET pin_salt = ?, pin_hash = ?, pin_iters = ?, updated_at = ? WHERE id = 1",
                (salt, digest, core.PIN_ITERATIONS, core.utc_now_iso(self.now())),
            )
            self.audit(conn, "staff", "event.pin_change", "")
        # A new PIN signs out every other staff device; the one that made the
        # change stays signed in so the organiser is not locked out mid-task.
        mine = self.bearer(req.headers)
        with self._staff_lock:
            self.staff_sessions = {t: exp for t, exp in self.staff_sessions.items() if t == mine}
        return json_response(200, {"ok": True})

    # -- the ways this event accepts payment --------------------------------- #
    #
    # A method belongs to the event, not to one page: every registration form
    # and every pass offers the same ways to pay. The handle is public by
    # nature (it is what a payer sends to), but a disabled method is never
    # shown and never leaked by the public endpoint. These rows are the only
    # place a destination comes from; nothing here is written into the source.

    @staticmethod
    def payment_payload(method: str, handle: str, amount: str = "", label: str = "") -> str:
        """The exact string one method's QR code encodes, or payments.ApiError.

        The payment module owns every rule: the handle and the amount are
        validated there, so a code is never built from a value a wallet would
        refuse. MAZA-S is a native Avalanche C-Chain transfer to the event's own
        0x address, so it needs no deployment configuration; USDC's ERC-20
        contract and decimals come from the deployment's environment.
        """
        return payments.payment_payload(method, handle, amount, label)

    def h_payment_methods(self, req: Request) -> Response:
        """The ways to pay, each with the exact string its QR code encodes.
        Public: a payer needs it. An event with no methods offers none, a
        disabled method is never listed, and a row that no longer validates
        (its handle, or an amount that no longer fits) is never drawn."""
        if not self.get_event():
            return json_response(200, [])
        out = []
        for m in self.db.list_payment_methods():
            if not m["enabled"]:
                continue
            try:
                payload = self.payment_payload(m["method"], m["handle"], m["amount"], m["label"])
            except payments.ApiError:
                continue  # a row that no longer validates is never drawn
            out.append({"method": m["method"], "label": m["label"], "handle": m["handle"], "payload": payload})
        return json_response(200, out)

    def h_staff_payment_methods(self, req: Request) -> Response:
        """What this event accepts, in the one order every view shows."""
        self.require_staff(req)
        self.require_event()
        return json_response(200, self.db.list_payment_methods())

    def h_staff_payment_method_set(self, req: Request) -> Response:
        """Add a method or replace the one already saved under that name."""
        self.require_staff(req)
        self.require_event()
        try:
            method = payments.validate_method(req.body.get("method"))
            handle = payments.validate_handle(method, req.body.get("handle"))
        except payments.ApiError as exc:
            # The payment module keeps its own error class so it can stand
            # alone; here it becomes the app's error, with the same status.
            raise ApiError(exc.status, exc.code, exc.message)
        label = req.body.get("label")
        if label is None:
            label = ""
        if not isinstance(label, str):
            raise ApiError(400, "invalid", "label must be text")
        label = core.clean_text(label, "label", max_len=payments.LABEL_MAX)
        raw_amount = req.body.get("amount")
        if raw_amount is None:
            raw_amount = ""
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, (str, int)):
            raise ApiError(400, "invalid", "amount must be text or a number")
        amount = str(raw_amount).strip()
        try:
            # Build the payload once to validate everything: the handle and
            # the amount per method. A method that cannot make a real code is
            # never stored.
            self.payment_payload(method, handle, amount, label)
        except payments.ApiError as exc:
            raise ApiError(exc.status, exc.code, exc.message)
        enabled = req.body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ApiError(400, "invalid", "enabled must be true or false")
        now_iso = core.utc_now_iso(self.now())
        held = self.db.one("SELECT 1 FROM payment_methods WHERE method = ?", (method,))
        row = self.db.set_payment_method(method, handle, label=label, amount=amount,
                                         enabled=enabled, now=now_iso)
        action = "payment_method.update" if held else "payment_method.add"
        with self.db.write() as conn:
            self.audit(conn, "staff", action, "{} {}".format(method, handle))
        return json_response(200, {"payment_method": row,
                                   "payment_methods": self.db.list_payment_methods()})

    def h_staff_payment_method_delete(self, req: Request, method: str) -> Response:
        """Remove a method the event no longer accepts."""
        self.require_staff(req)
        self.require_event()
        if method not in payments.PAYMENT_METHODS:
            raise ApiError(404, "not_found", "This event has no such payment method.")
        if not self.db.delete_payment_method(method):
            raise ApiError(404, "not_found", "This event has no such payment method.")
        with self.db.write() as conn:
            self.audit(conn, "staff", "payment_method.delete", method)
        return json_response(200, {"ok": True, "payment_methods": self.db.list_payment_methods()})

    def h_staff_session_create(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        fields = self._session_fields(req.body)
        with self.db.write() as conn:
            cur = conn.execute(
                "INSERT INTO sessions (label, date, grand_entry, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                (fields["label"], fields["date"], fields["grand_entry"], fields["notes"], core.utc_now_iso(self.now())),
            )
            self.audit(conn, "staff", "session.create", "{} {} {}".format(fields["label"], fields["date"], fields["grand_entry"]))
            session_id = cur.lastrowid
        return json_response(201, {"session": dict(self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,)))})

    def h_staff_session_update(self, req: Request, session_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        if not row:
            raise ApiError(404, "not_found", "No session with that id.")
        fields = self._session_fields(req.body, current=row)
        archived = bool(row["archived"])
        if "archived" in req.body:
            archived = core.clean_bool(req.body["archived"], "archived")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE sessions SET label = ?, date = ?, grand_entry = ?, notes = ?, archived = ? WHERE id = ?",
                (fields["label"], fields["date"], fields["grand_entry"], fields["notes"], int(archived), session_id),
            )
            self.audit(conn, "staff", "session.update", "{} {} {}".format(fields["label"], fields["date"], fields["grand_entry"]))
        return json_response(200, {"session": dict(self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,)))})

    def h_staff_session_delete(self, req: Request, session_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not row:
                raise ApiError(404, "not_found", "No session with that id.")
            used = conn.execute(
                "SELECT (SELECT COUNT(*) FROM checkins WHERE session_id = ?) "
                "+ (SELECT COUNT(*) FROM drum_checkins WHERE session_id = ?) "
                "+ (SELECT COUNT(*) FROM ledger WHERE session_id = ?)",
                (session_id, session_id, session_id),
            ).fetchone()[0]
            if used:
                conn.execute("UPDATE sessions SET archived = 1 WHERE id = ?", (session_id,))
                self.audit(conn, "staff", "session.archive", row["label"])
                return json_response(200, {"archived": True})
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self.audit(conn, "staff", "session.delete", row["label"])
        return json_response(200, {"deleted": True})

    def h_staff_category_create(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        fields = self._category_fields(req.body)
        with self.db.write() as conn:
            order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM categories").fetchone()[0]
            cur = conn.execute(
                "INSERT INTO categories (division, age_group, style, name, sort_order) VALUES (?, ?, ?, ?, ?)",
                (fields["division"], fields["age_group"], fields["style"], fields["name"], order),
            )
            self.audit(conn, "staff", "category.create", fields["name"])
            category_id = cur.lastrowid
        return json_response(201, {"category": self.category_public(self.db.one("SELECT * FROM categories WHERE id = ?", (category_id,)))})

    def h_staff_category_update(self, req: Request, category_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        row = self.db.one("SELECT * FROM categories WHERE id = ?", (category_id,))
        if not row:
            raise ApiError(404, "not_found", "No category with that id.")
        fields = self._category_fields(req.body, current=row)
        archived = bool(row["archived"])
        if "archived" in req.body:
            archived = core.clean_bool(req.body["archived"], "archived")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE categories SET division = ?, age_group = ?, style = ?, name = ?, archived = ? WHERE id = ?",
                (fields["division"], fields["age_group"], fields["style"], fields["name"], int(archived), category_id),
            )
            self.audit(conn, "staff", "category.update", fields["name"])
        return json_response(200, {"category": self.category_public(self.db.one("SELECT * FROM categories WHERE id = ?", (category_id,)))})

    def h_staff_category_delete(self, req: Request, category_id: int) -> Response:
        self.require_staff(req)
        self.require_event()
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
            if not row:
                raise ApiError(404, "not_found", "No category with that id.")
            used = conn.execute("SELECT COUNT(*) FROM dancers WHERE category_id = ?", (category_id,)).fetchone()[0]
            if used:
                conn.execute("UPDATE categories SET archived = 1 WHERE id = ?", (category_id,))
                self.audit(conn, "staff", "category.archive", row["name"])
                return json_response(200, {"archived": True})
            conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
            self.audit(conn, "staff", "category.delete", row["name"])
        return json_response(200, {"deleted": True})

    def h_staff_audit(self, req: Request) -> Response:
        self.require_staff(req)
        self.require_event()
        limit = self.qs_int(req.qs("limit"), "limit", lo=1, hi=500, default=60)
        rows = self.db.all("SELECT at, actor, action, detail FROM audit ORDER BY id DESC LIMIT ?", (limit,))
        return json_response(200, {"audit": [dict(r) for r in rows]})

    # ------------------------------------------------------------------ #
    # Static files
    # ------------------------------------------------------------------ #

    # The page's head names the EVENT, not the app. A link preview, a crawler, or a
    # phone whose JavaScript has not run yet reads this markup, not what the page
    # renames itself to afterwards, so the server fills the names in.
    PAGE_TITLE_MARK = "__PAGE_TITLE__"
    PAGE_DESCRIPTION_MARK = "__PAGE_DESCRIPTION__"
    GENERIC_DESCRIPTION = ("Grand Entry times, dancer check-in, contest points, campsite, vendor and drum group "
                            "registration for your pow wow.")

    def page_head(self) -> tuple:
        """The event's name and the description for the page's head."""
        event = self.get_event()
        name = str(event.get("name") or "").strip() if event else ""
        if not name:
            return APP_NAME, self.GENERIC_DESCRIPTION
        description = ("Grand Entry times, dancer check-in, contest points, campsite, vendor and drum group "
                       "registration for {}.".format(name))
        return name, description

    def fill_page_marks(self, data: bytes, as_json: bool = False) -> bytes:
        """Put the event's name into the markup.

        HTML and JSON need different escaping: the same name is markup in one and a
        string literal in the other, and each has its own way of breaking out.
        """
        title, description = self.page_head()
        encode = (lambda value: json.dumps(value)[1:-1]) if as_json else escape
        marks = {self.PAGE_TITLE_MARK: encode(title), self.PAGE_DESCRIPTION_MARK: encode(description)}
        # ONE pass: the text that is written is never scanned again, so an event whose
        # NAME contains a marker cannot make that marker reappear in the page.
        filled = re.sub(r"__PAGE_TITLE__|__PAGE_DESCRIPTION__",
                        lambda match: marks[match.group(0)], data.decode("utf-8"))
        return filled.encode("utf-8")

    def serve_static(self, path: str, method: str, headers) -> Response:
        rel = unquote(urlsplit(path).path).lstrip("/") or "index.html"
        if rel.split("/", 1)[0] == "api":
            return json_response(404, {"error": {"code": "not_found", "message": "Unknown API route."}})
        candidate = (self.static_dir / rel).resolve()
        try:
            candidate.relative_to(self.static_dir)
        except ValueError:
            return json_response(404, {"error": {"code": "not_found", "message": "Not found."}})
        if not candidate.is_file():
            if not Path(rel).suffix:
                candidate = self.static_dir / "index.html"  # SPA fallback
                if not candidate.is_file():
                    return self._text(404, "Not found")
            else:
                return self._text(404, "Not found")
        ext = candidate.suffix.lower()
        content_type = CONTENT_TYPES.get(ext, "application/octet-stream")
        extra = {"Cache-Control": "no-cache"}
        if ext in (".html", ".webmanifest") or candidate.name == "sw.js":
            extra["Cache-Control"] = "no-cache"
        data = candidate.read_bytes()
        if candidate.name == "index.html":
            data = self.fill_page_marks(data)
        elif candidate.name == "manifest.webmanifest":
            data = self.fill_page_marks(data, as_json=True)
        # The tag must follow the bytes that are SERVED: the page's title carries the
        # event's name, so a tag built from the file alone would let a stale title be
        # answered out of a cache.
        etag = '"{}"'.format(hashlib.sha1(data).hexdigest()[:20])
        extra["ETag"] = etag
        if headers.get("If-None-Match") == etag:
            return Response(304, b"", "text/plain", {"ETag": etag, "Cache-Control": "no-cache"})
        return Response(200, b"" if method == "HEAD" else data, content_type, extra)

    @staticmethod
    def _text(status: int, text: str) -> Response:
        return Response(status, text.encode("utf-8"), "text/plain; charset=utf-8", {"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ #
    # Routing
    # ------------------------------------------------------------------ #

    def _build_routes(self) -> list:
        R = []
        r = R.append
        r(("GET", re.compile(r"^/api/health$"), self.h_health, None))
        r(("GET", re.compile(r"^/api/bootstrap$"), self.h_bootstrap, None))
        r(("POST", re.compile(r"^/api/setup$"), self.h_setup, None))
        r(("POST", re.compile(r"^/api/dancers$"), self.h_dancer_create, None))
        r(("POST", re.compile(r"^/api/dancers/lookup$"), self.h_dancer_lookup, None))
        r(("GET", re.compile(r"^/api/dancers/(\d+)$"), self.h_dancer_get, ("dancer_id",)))
        r(("PATCH", re.compile(r"^/api/dancers/(\d+)$"), self.h_dancer_update, ("dancer_id",)))
        r(("DELETE", re.compile(r"^/api/dancers/(\d+)$"), self.h_dancer_withdraw, ("dancer_id",)))
        r(("GET", re.compile(r"^/api/dancers/(\d+)/pass$"), self.h_dancer_pass, ("dancer_id",)))
        r(("GET", re.compile(r"^/api/dancers/(\d+)/points$"), self.h_dancer_points, ("dancer_id",)))
        r(("GET", re.compile(r"^/api/standings$"), self.h_standings, None))
        r(("POST", re.compile(r"^/api/campsites$"), self.h_campsite_create, None))
        r(("GET", re.compile(r"^/api/campsites/([^/]+)$"), self.h_campsite_get, ("code",)))
        r(("PATCH", re.compile(r"^/api/campsites/([^/]+)$"), self.h_campsite_update, ("code",)))
        r(("POST", re.compile(r"^/api/campsites/([^/]+)/cancel$"), self.h_campsite_cancel, ("code",)))
        r(("POST", re.compile(r"^/api/vendors$"), self.h_vendor_create, None))
        r(("GET", re.compile(r"^/api/vendors/([^/]+)$"), self.h_vendor_get, ("code",)))
        r(("PATCH", re.compile(r"^/api/vendors/([^/]+)$"), self.h_vendor_update, ("code",)))
        r(("POST", re.compile(r"^/api/vendors/([^/]+)/cancel$"), self.h_vendor_cancel, ("code",)))
        r(("POST", re.compile(r"^/api/drum-groups$"), self.h_drum_group_create, None))
        r(("GET", re.compile(r"^/api/drum-groups/([^/]+)$"), self.h_drum_group_get, ("code",)))
        r(("PATCH", re.compile(r"^/api/drum-groups/([^/]+)$"), self.h_drum_group_update, ("code",)))
        r(("POST", re.compile(r"^/api/drum-groups/([^/]+)/cancel$"), self.h_drum_group_cancel, ("code",)))
        r(("POST", re.compile(r"^/api/staff/session$"), self.h_staff_login, None))
        r(("DELETE", re.compile(r"^/api/staff/session$"), self.h_staff_logout, None))
        r(("GET", re.compile(r"^/api/staff/summary$"), self.h_staff_summary, None))
        r(("GET", re.compile(r"^/api/staff/dancers$"), self.h_staff_dancers, None))
        r(("POST", re.compile(r"^/api/staff/dancers$"), self.h_staff_dancer_create, None))
        r(("GET", re.compile(r"^/api/staff/dancers/(\d+)$"), self.h_staff_dancer_get, ("dancer_id",)))
        r(("PATCH", re.compile(r"^/api/staff/dancers/(\d+)$"), self.h_staff_dancer_update, ("dancer_id",)))
        r(("POST", re.compile(r"^/api/staff/checkins$"), self.h_staff_checkin, None))
        r(("GET", re.compile(r"^/api/staff/checkins$"), self.h_staff_checkins_list, None))
        r(("DELETE", re.compile(r"^/api/staff/checkins/(\d+)/(\d+)$"), self.h_staff_checkin_undo, ("dancer_id", "session_id")))
        r(("POST", re.compile(r"^/api/staff/points$"), self.h_staff_points_create, None))
        r(("GET", re.compile(r"^/api/staff/points$"), self.h_staff_points_list, None))
        r(("DELETE", re.compile(r"^/api/staff/points/(\d+)$"), self.h_staff_points_void, ("entry_id",)))
        r(("GET", re.compile(r"^/api/staff/campsites$"), self.h_staff_campsites, None))
        r(("GET", re.compile(r"^/api/staff/vendors$"), self.h_staff_vendors, None))
        r(("POST", re.compile(r"^/api/staff/vendors$"), self.h_staff_vendor_create, None))
        r(("GET", re.compile(r"^/api/staff/vendors/(\d+)$"), self.h_staff_vendor_get, ("vendor_id",)))
        r(("PATCH", re.compile(r"^/api/staff/vendors/(\d+)$"), self.h_staff_vendor_update, ("vendor_id",)))
        r(
            (
                "POST",
                re.compile(r"^/api/staff/vendors/(\d+)/(checkin|checkout|cancel|reopen)$"),
                self.h_staff_vendor_transition,
                ("vendor_id", "action"),
            )
        )
        r(("GET", re.compile(r"^/api/staff/drum-groups$"), self.h_staff_drum_groups, None))
        r(("POST", re.compile(r"^/api/staff/drum-groups$"), self.h_staff_drum_group_create, None))
        r(("GET", re.compile(r"^/api/staff/drum-groups/(\d+)$"), self.h_staff_drum_group_get, ("drum_group_id",)))
        r(("PATCH", re.compile(r"^/api/staff/drum-groups/(\d+)$"), self.h_staff_drum_group_update, ("drum_group_id",)))
        r(("POST", re.compile(r"^/api/staff/drum-groups/(\d+)/checkin$"), self.h_staff_drum_group_checkin, ("drum_group_id",)))
        r(
            (
                "DELETE",
                re.compile(r"^/api/staff/drum-groups/(\d+)/checkins/(\d+)$"),
                self.h_staff_drum_group_checkin_undo,
                ("drum_group_id", "session_id"),
            )
        )
        r(
            (
                "POST",
                re.compile(r"^/api/staff/drum-groups/(\d+)/(checkout|cancel|reopen)$"),
                self.h_staff_drum_group_transition,
                ("drum_group_id", "action"),
            )
        )
        r(("PATCH", re.compile(r"^/api/staff/campsites/(\d+)$"), self.h_staff_campsite_update, ("campsite_id",)))
        r(
            (
                "POST",
                re.compile(r"^/api/staff/campsites/(\d+)/(checkin|checkout|cancel|reopen)$"),
                self.h_staff_campsite_transition,
                ("campsite_id", "action"),
            )
        )
        r(("GET", re.compile(r"^/api/staff/royalty$"), self.h_staff_royalty_list, None))
        r(("POST", re.compile(r"^/api/staff/royalty$"), self.h_staff_royalty_create, None))
        r(("PATCH", re.compile(r"^/api/staff/royalty/(\d+)$"), self.h_staff_royalty_update, ("royalty_id",)))
        r(("GET", re.compile(r"^/api/staff/event$"), self.h_staff_event_get, None))
        r(("PATCH", re.compile(r"^/api/staff/event$"), self.h_staff_event_update, None))
        r(("POST", re.compile(r"^/api/staff/event/pin$"), self.h_staff_event_pin, None))
        r(("GET", re.compile(r"^/api/payment-methods$"), self.h_payment_methods, None))
        r(("GET", re.compile(r"^/api/staff/payment-methods$"), self.h_staff_payment_methods, None))
        r(("POST", re.compile(r"^/api/staff/payment-methods$"), self.h_staff_payment_method_set, None))
        r(
            (
                "DELETE",
                re.compile(r"^/api/staff/payment-methods/([^/]+)$"),
                self.h_staff_payment_method_delete,
                ("method",),
            )
        )
        r(("POST", re.compile(r"^/api/staff/sessions$"), self.h_staff_session_create, None))
        r(("PATCH", re.compile(r"^/api/staff/sessions/(\d+)$"), self.h_staff_session_update, ("session_id",)))
        r(("DELETE", re.compile(r"^/api/staff/sessions/(\d+)$"), self.h_staff_session_delete, ("session_id",)))
        r(("POST", re.compile(r"^/api/staff/categories$"), self.h_staff_category_create, None))
        r(("PATCH", re.compile(r"^/api/staff/categories/(\d+)$"), self.h_staff_category_update, ("category_id",)))
        r(("DELETE", re.compile(r"^/api/staff/categories/(\d+)$"), self.h_staff_category_delete, ("category_id",)))
        r(("GET", re.compile(r"^/api/staff/audit$"), self.h_staff_audit, None))
        return R

    def handle_api(self, req: Request) -> Response:
        allowed = set()
        path_matched = False
        for method, pattern, handler, names in self.routes:
            m = pattern.match(req.path)
            if not m:
                continue
            path_matched = True
            allowed.add(method)
            # HEAD is served by the GET handler; the transport drops the body.
            if method != req.method and not (method == "GET" and req.method == "HEAD"):
                continue
            kwargs = {n: (int(v) if n.endswith("_id") else v) for n, v in zip(names or (), m.groups())}
            if req.path.startswith("/api/staff/") and handler not in (self.h_staff_login,):
                self.require_staff(req)
            if handler in (self.h_dancer_update, self.h_dancer_withdraw) and not self.bearer(req.headers):
                raise ApiError(401, "unauthorized", "This pass is needed to make that change.")
            return handler(req, **kwargs)
        if path_matched:
            return json_response(
                405,
                {"error": {"code": "method_not_allowed", "message": "Use {}.".format(", ".join(sorted(allowed)))}},
                {"Allow": ", ".join(sorted(allowed))},
            )
        return json_response(404, {"error": {"code": "not_found", "message": "Unknown API route."}})

    def handle(self, method: str, raw_path: str, headers, body_raw: bytes, peer: str) -> Response:
        started = time.monotonic()
        split = urlsplit(raw_path)
        path = split.path
        try:
            query = {k: v[0] for k, v in parse_qs(split.query, keep_blank_values=True).items()}
            body = None
            if method in ("POST", "PATCH", "PUT", "DELETE"):
                body = parse_json_body(body_raw) if body_raw else {}
            req = Request(method, path, query, body, headers, client_ip(headers, peer))
            if path == "/api" or path.startswith("/api/"):
                resp = self.handle_api(req)
            else:
                resp = self.serve_static(raw_path, method, headers)
        except ApiError as exc:
            extra = {}
            if exc.status == 429 and "retry_after" in exc.extra:
                extra["Retry-After"] = str(exc.extra["retry_after"])
            if exc.status == 401:
                extra["WWW-Authenticate"] = "Bearer realm=\"staff\""
            resp = json_response(exc.status, exc.payload(), extra)
        except Exception:  # never drop the connection without a response
            traceback.print_exc(file=sys.stderr)
            resp = json_response(500, {"error": {"code": "internal", "message": "Something went wrong on our side."}})
        resp.headers.update({k: v for k, v in SECURITY_HEADERS.items() if k not in resp.headers})
        resp.headers.setdefault("Cache-Control", "no-store")
        sys.stderr.write(
            "{} {} {} -> {} ({}ms)\n".format(
                datetime.now(timezone.utc).strftime("%H:%M:%S"), method, path, resp.status, int((time.monotonic() - started) * 1000)
            )
        )
        sys.stderr.flush()
        return resp


class Handler(BaseHTTPRequestHandler):
    app: App = None  # set by serve()
    server_version = "powwow"
    protocol_version = "HTTP/1.1"
    timeout = 30

    def _run(self, method: str) -> None:
        try:
            length_header = self.headers.get("Content-Length")
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                self.close_connection = True
                self._respond(Response(411, b'{"error":{"code":"length_required","message":"Chunked bodies are not supported."}}', "application/json; charset=utf-8"))
                return
            try:
                length = int(length_header or 0)
            except ValueError:
                self.close_connection = True
                self._respond(Response(400, b'{"error":{"code":"bad_request","message":"Invalid Content-Length."}}', "application/json; charset=utf-8"))
                return
            if length > MAX_BODY_BYTES:
                self.close_connection = True
                self._drain(length)
                sys.stderr.write(
                    "{} {} {} -> 413 (refused: declared {} bytes, limit {})\n".format(
                        datetime.now(timezone.utc).strftime("%H:%M:%S"), method, self.path, length, MAX_BODY_BYTES
                    )
                )
                self._respond(
                    Response(
                        413,
                        b'{"error":{"code":"too_large","message":"Request body is too large."}}',
                        "application/json; charset=utf-8",
                    )
                )
                return
            raw = self.rfile.read(length) if length > 0 else b""
            peer = self.client_address[0] if self.client_address else "?"
            self._respond(self.app.handle(method, self.path, self.headers, raw, peer))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def _drain(self, length: int) -> int:
        """Read and discard the body of a request that will be refused.

        The answer then reaches a proxy after its last byte instead of racing
        its write. Bounded by bytes and by time, so a sender that stops cannot
        hold the thread: returns the number of bytes discarded."""
        remaining = min(length, DRAIN_MAX_BYTES)
        deadline = time.monotonic() + DRAIN_SECONDS
        discarded = 0
        try:
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    break
                discarded += len(chunk)
                remaining -= len(chunk)
        except OSError:  # the time ran out, or the peer gave up: answer anyway
            pass
        finally:
            self.connection.settimeout(self.timeout)
        return discarded

    def _respond(self, resp: Response) -> None:
        self.send_response(resp.status)
        if resp.content_type and resp.status not in (204, 304):
            self.send_header("Content-Type", resp.content_type)
        for key, value in resp.headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(resp.data)))
        self.end_headers()
        if resp.data and self.command != "HEAD":
            self.wfile.write(resp.data)

    def do_GET(self) -> None:
        self._run("GET")

    def do_HEAD(self) -> None:
        self._run("HEAD")

    def do_POST(self) -> None:
        self._run("POST")

    def do_PATCH(self) -> None:
        self._run("PATCH")

    def do_PUT(self) -> None:
        self._run("PUT")

    def do_DELETE(self) -> None:
        self._run("DELETE")

    def do_OPTIONS(self) -> None:
        self._respond(Response(204, b"", "text/plain", {"Allow": "GET, HEAD, POST, PATCH, DELETE"}))

    def log_message(self, fmt: str, *args) -> None:  # app.handle writes the real log line
        return


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        """A peer that vanishes mid-request is routine (flaky phones), not a
        fault: one log line instead of the stdlib's twenty-line traceback.
        This covers resets while the request line is still being read and
        the stdlib's own error replies hitting a dead socket. Any other
        exception keeps the full traceback.

        Runs in the per-connection handler thread, already handling one
        exception, and must never raise: a second one would escape into the
        thread and be reported by threading's excepthook, which is the noise
        this override exists to remove."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            sys.stderr.write(
                "{} client went away mid-request ({})\n".format(
                    datetime.now(timezone.utc).strftime("%H:%M:%S"), type(exc).__name__
                )
            )
            sys.stderr.flush()
            return
        super().handle_error(request, client_address)


def serve(app: App, host: str, port: int) -> Server:
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = Server((host, port), handler)
    return server
