"""Pure, dependency-free domain logic for the powwow check-in and points app.

Nothing in this module touches the network, the clock or the database: every
function takes what it needs as an argument, so the rules can be unit-tested
without a server. api.py is a thin HTTP/SQL shell around these functions.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, available_timezones

# Valid IANA zone names, read once (the walk is not cheap and never changes at runtime).
TZ_NAMES = frozenset(available_timezones())

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class ApiError(Exception):
    """A client-visible failure: HTTP status + machine code + human message."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self) -> dict:
        err = {"code": self.code, "message": self.message}
        err.update(self.extra)
        return {"error": err}


# --------------------------------------------------------------------------- #
# Field limits and vocabulary
# --------------------------------------------------------------------------- #

LIMITS = {
    "event_name": 80,
    "location": 160,
    "session_label": 60,
    "session_notes": 200,
    "category_field": 40,  # division / age group / style / name
    "name": 60,  # first / last / lead / royalty name
    "affiliation": 80,
    "phone": 15,
    "dancer_notes": 200,
    "royalty_title": 60,
    "royalty_division": 40,
    "unit_detail": 40,
    "campsite_notes": 300,
    "spot": 24,
    "booth": 24,
    "booth_detail": 40,
    "vendor_goods": 200,
    "vendor_notes": 300,
    "drum_group_notes": 300,
    "drum": 24,  # the drum or arbor a group is assigned at check-in
    "points_note": 120,
    "staff_label": 40,
}

DANCER_STATUSES = ("active", "withdrawn")
CAMP_STATUS = ("registered", "checked_in", "departed", "cancelled")
UNIT_TYPES = ("tent", "rv", "tipi", "van", "other")
# A vendor moves through the same arrival states as a campsite.
VENDOR_STATUS = ("registered", "checked_in", "departed", "cancelled")
VENDOR_TYPES = ("food", "jewelry", "art", "clothing", "music", "info", "other")
# A drum group arrives and leaves like a vendor: it is one group, checked in whole.
DRUM_GROUP_STATUS = ("registered", "checked_in", "departed", "cancelled")
SESSION_STATUSES = ("upcoming", "checkin_open", "live", "closed")
# What the points ledger can hold. A drum group earns like a dancer: one entry
# per Grand Entry check-in, plus placements and manual adjustments.
POINTS_SUBJECTS = ("dancer", "royalty", "drum_group")
POINTS_REASONS = {
    "dancer": ("checkin", "place", "manual"),
    "royalty": ("attendance", "participation", "platform", "manual"),
    "drum_group": ("checkin", "place", "manual"),
}

# How long a staff sign-in lasts (seconds). Re-entering the PIN is cheap, and
# a shared tablet at the registration table should not hold a session forever.
STAFF_SESSION_SECONDS = 12 * 3600

# Contest categories are seeded from these building blocks at first setup and
# are fully editable afterwards (every powwow draws its own lines).
DIVISIONS = (("M", "Men's"), ("W", "Women's"), ("X", "Co-ed"))
# Chicken Dance is listed under the Men's styles; Specials closes each division's list.
STYLES = {
    "M": ("Northern Traditional", "Southern Traditional", "Grass Dance", "Fancy Dance", "Chicken Dance", "Specials"),
    "W": ("Northern Traditional", "Southern Traditional", "Jingle Dress", "Fancy Shawl", "Specials"),
    "X": ("All styles",),
}
AGE_GROUPS = (
    ("G", "Golden Age (55+)"),
    ("A", "Adult (18-54)"),
    ("T", "Teen (13-17)"),
    ("J", "Junior (6-12)"),
)
TINY_TOTS = ("X", "Tiny Tots (0-5)")

DEFAULT_RULES = {
    "checkin": 5,
    "places": {"1": 5, "2": 3, "3": 1},
    "checkin_opens_min": 120,
    "checkin_closes_min": 60,
}


def default_categories() -> list:
    """Return the starter contest categories in display order."""
    rows = []
    order = 0
    for age_key, age_label in AGE_GROUPS:
        for div_key, div_label in DIVISIONS[:2]:
            for style in STYLES[div_key]:
                rows.append(
                    {
                        "division": div_label,
                        "age_group": age_label,
                        "style": style,
                        "name": "{} {} {}".format(age_label.split(" (")[0], div_label, style),
                        "sort_order": order,
                    }
                )
                order += 1
    rows.append(
        {
            "division": DIVISIONS[2][1],
            "age_group": TINY_TOTS[1],
            "style": STYLES["X"][0],
            "name": "Tiny Tots",
            "sort_order": order,
        }
    )
    return rows


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_PIN_RE = re.compile(r"^\d{4,10}$")
_CODE_RE = re.compile(r"^[A-Z2-9]{6}$")


def clean_text(
    value: Any, field: str, *, max_len: int, required: bool = False, min_len: int = 0
) -> str:
    """Normalise a short free-text field: strip, collapse whitespace, bound length."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ApiError(400, "invalid", "{} must be text".format(field))
    # Tab and line breaks are ordinary whitespace (pasted lists contain them);
    # every other control character is refused.
    if any((ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127 for ch in value):
        raise ApiError(400, "invalid", "{} must not contain control characters".format(field))
    value = " ".join(value.split())
    if required and not value:
        raise ApiError(400, "missing", "{} is required".format(field))
    if value and len(value) < min_len:
        raise ApiError(400, "invalid", "{} is too short".format(field))
    if len(value) > max_len:
        raise ApiError(
            400, "too_long", "{} must be {} characters or fewer".format(field, max_len)
        )
    return value


def clean_phone(value: Any, field: str = "phone", *, required: bool = False) -> str:
    """Keep digits only; 7-15 digits when present."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ApiError(400, "invalid", "{} must be text".format(field))
    digits = re.sub(r"\D", "", value)
    if not digits and not required:
        return ""
    if not 7 <= len(digits) <= 15:
        raise ApiError(400, "invalid", "{} must be 7 to 15 digits".format(field))
    return digits


def clean_int(
    value: Any,
    field: str,
    *,
    lo: int,
    hi: int,
    required: bool = True,
    default: Optional[int] = None,
) -> Optional[int]:
    """Strict integer: JSON numbers only, no booleans, no fractional values."""
    if value is None or value == "":
        if default is not None:
            return default
        if required:
            raise ApiError(400, "missing", "{} is required".format(field))
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(400, "invalid", "{} must be a whole number".format(field))
    if isinstance(value, float):
        if not value.is_integer():
            raise ApiError(400, "invalid", "{} must be a whole number".format(field))
        value = int(value)
    if not lo <= value <= hi:
        raise ApiError(
            400, "out_of_range", "{} must be between {} and {}".format(field, lo, hi)
        )
    return int(value)


def clean_bool(value: Any, field: str, *, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ApiError(400, "invalid", "{} must be true or false".format(field))
    return value


def clean_choice(value: Any, field: str, choices: tuple, *, default: Optional[str] = None) -> Optional[str]:
    if value is None:
        if default is not None:
            return default
        raise ApiError(400, "missing", "{} is required".format(field))
    if not isinstance(value, str) or value not in choices:
        raise ApiError(400, "invalid", "{} must be one of: {}".format(field, ", ".join(choices)))
    return value


def clean_date(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ApiError(400, "invalid", "{} must be a date like 2026-08-14".format(field))
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ApiError(400, "invalid", "{} is not a real calendar date".format(field))
    return value


def clean_time(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _TIME_RE.match(value):
        raise ApiError(400, "invalid", "{} must be a 24-hour time like 13:00 or 19:00".format(field))
    return value


def clean_tz(value: Any, field: str = "tz") -> str:
    if not isinstance(value, str) or value not in TZ_NAMES:
        raise ApiError(400, "invalid", "{} must be an IANA time zone such as America/Denver".format(field))
    return value


def clean_pin(value: Any, field: str = "pin") -> str:
    if not isinstance(value, str) or not _PIN_RE.match(value):
        raise ApiError(400, "invalid", "{} must be 4 to 10 digits".format(field))
    return value


def clean_rules(value: Any) -> dict:
    """Validate the contest points rules. The whole object is replaced on save."""
    if not isinstance(value, dict):
        raise ApiError(400, "invalid", "rules must be an object")
    raw_places = value.get("places", DEFAULT_RULES["places"])
    if not isinstance(raw_places, dict) or not raw_places:
        raise ApiError(400, "invalid", "rules.places must be a non-empty object like {\"1\": 5, \"2\": 3}")
    places = {}
    for key, pts in raw_places.items():
        try:
            place = int(str(key))
        except ValueError:
            raise ApiError(400, "invalid", "rules.places keys must be place numbers (1, 2, 3 ...)")
        if not 1 <= place <= 10:
            raise ApiError(400, "out_of_range", "rules.places keys must be between 1 and 10")
        places[str(place)] = clean_int(pts, "rules.places[{}]".format(place), lo=0, hi=1000)
    ordered = {k: places[k] for k in sorted(places, key=int)}
    return {
        "checkin": clean_int(value.get("checkin", DEFAULT_RULES["checkin"]), "rules.checkin", lo=0, hi=1000),
        "places": ordered,
        "checkin_opens_min": clean_int(
            value.get("checkin_opens_min", DEFAULT_RULES["checkin_opens_min"]),
            "rules.checkin_opens_min",
            lo=0,
            hi=720,
        ),
        "checkin_closes_min": clean_int(
            value.get("checkin_closes_min", DEFAULT_RULES["checkin_closes_min"]),
            "rules.checkin_closes_min",
            lo=0,
            hi=720,
        ),
    }


def clean_category_fields(value: Any, field: str) -> str:
    return clean_text(value, field, max_len=LIMITS["category_field"], required=True, min_len=2)


# --------------------------------------------------------------------------- #
# Secrets: staff PIN hashing, tokens, public codes, QR payloads
# --------------------------------------------------------------------------- #

PIN_ITERATIONS = 200_000
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L: read aloud safely
QR_PREFIX = "PWH1"


def hash_pin(pin: str) -> tuple:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PIN_ITERATIONS)
    return base64.b64encode(salt).decode("ascii"), base64.b64encode(digest).decode("ascii")


def verify_pin(pin: str, salt_b64: str, digest_b64: str, iterations: int = PIN_ITERATIONS) -> bool:
    try:
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
    except (ValueError, TypeError):
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(candidate, expected)


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def random_code(length: int, alphabet: str = CODE_ALPHABET) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(length))


def format_setup_key() -> str:
    """A one-time claim key for a fresh instance: XXXX-XXXX-XXXX."""
    raw = random_code(12)
    return "-".join(raw[i : i + 4] for i in range(0, 12, 4))


def qr_payload(kind: str, ident: Any) -> str:
    """What the on-screen QR encodes. Staff scanners parse it with parse_qr()."""
    if kind == "dancer":
        return "{}-D-{}".format(QR_PREFIX, int(ident))
    if kind == "campsite":
        return "{}-C-{}".format(QR_PREFIX, ident)
    if kind == "vendor":
        return "{}-V-{}".format(QR_PREFIX, ident)
    if kind == "drum_group":
        return "{}-G-{}".format(QR_PREFIX, ident)
    raise ValueError("unknown qr kind: {}".format(kind))


# Kind letter, then a contestant number (at most six digits, no leading zero)
# or a six-character campsite, vendor or drum group code. Plain ASCII only, and
# only spaces, tabs and line breaks are forgiven at the two ends: exactly what
# the browser reads (parseQr() in static/js/qr.js).
_QR_RE = re.compile(r"^(?:PWH|PWH1)-(D|C|V|G)-([1-9][0-9]{0,5}|[A-Z2-9]{6})$", re.IGNORECASE | re.ASCII)
_QR_EDGES = " \t\r\n\f\v"

_QR_KINDS = {"D": "dancer", "C": "campsite", "V": "vendor", "G": "drum_group"}


def parse_qr(text: str) -> Optional[dict]:
    """Return {kind, number|code} for a valid pass QR payload, else None.

    The kind letter is what tells a code from a contestant number, so a
    code made of digits only is still a code.
    """
    if not isinstance(text, str):
        return None
    m = _QR_RE.match(text.strip(_QR_EDGES))
    if not m:
        return None
    kind = _QR_KINDS[m.group(1).upper()]
    ident = m.group(2).upper()
    if kind == "dancer":
        if not ident.isdigit():
            return None
        return {"kind": "dancer", "number": int(ident)}
    if _CODE_RE.match(ident):
        return {"kind": kind, "code": ident}
    return None


# --------------------------------------------------------------------------- #
# Time: sessions, check-in windows, status
# --------------------------------------------------------------------------- #


def utc_now_iso(now: Optional[datetime] = None) -> str:
    """ISO-8601 UTC with second precision, e.g. 2026-08-14T18:03:02Z."""
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        raise ValueError("utc_now_iso needs an aware datetime")
    return now.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def session_times(session: dict, rules: dict, tz: ZoneInfo) -> dict:
    """Absolute (aware) datetimes for one session: when check-in opens, Grand Entry starts, check-in closes."""
    day = date.fromisoformat(session["date"])
    hour, minute = (int(x) for x in session["grand_entry"].split(":"))
    starts = datetime.combine(day, time(hour, minute), tzinfo=tz)
    return {
        "starts": starts,
        "opens": starts - timedelta(minutes=rules["checkin_opens_min"]),
        "closes": starts + timedelta(minutes=rules["checkin_closes_min"]),
    }


def session_status(session: dict, rules: dict, tz: ZoneInfo, now: datetime) -> str:
    t = session_times(session, rules, tz)
    if now < t["opens"]:
        return "upcoming"
    if now < t["starts"]:
        return "checkin_open"
    if now < t["closes"]:
        return "live"
    return "closed"


def pick_active_session(sessions: list, rules: dict, tz: ZoneInfo, now: datetime) -> Optional[int]:
    """The session staff most likely mean right now: one whose check-in window is
    open or that is live, else the next upcoming one, else the most recent."""
    if not sessions:
        return None
    best = None
    for s in sessions:
        t = session_times(s, rules, tz)
        status = session_status(s, rules, tz, now)
        if status in ("checkin_open", "live"):
            bucket = 0
        elif status == "upcoming":
            bucket = 1
        else:
            bucket = 2
        key = (bucket, abs((t["starts"] - now).total_seconds()), s["id"])
        if best is None or key < best:
            best = key
    return best[2] if best else None


def event_days(start_date: str, end_date: str) -> list:
    """Inclusive list of YYYY-MM-DD days for the event."""
    d0 = date.fromisoformat(start_date)
    d1 = date.fromisoformat(end_date)
    if d1 < d0:
        raise ApiError(400, "invalid", "end_date must not be before start_date")
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def date_shift(iso_date: str, days: int) -> str:
    """Move a YYYY-MM-DD date by whole days (negative goes earlier)."""
    return (date.fromisoformat(iso_date) + timedelta(days=days)).isoformat()


def default_sessions(start_date: str, end_date: str) -> list:
    """Starter schedule: an afternoon and an evening Grand Entry on each event day."""
    rows = []
    for day in event_days(start_date, end_date):
        rows.append({"label": "Afternoon Session", "date": day, "grand_entry": "13:00", "notes": ""})
        rows.append({"label": "Evening Session", "date": day, "grand_entry": "19:00", "notes": ""})
    return rows


# --------------------------------------------------------------------------- #
# Standings
# --------------------------------------------------------------------------- #


def assign_ranks(rows: list) -> list:
    """Sort by points (desc) then number/name; tied totals share a rank (1, 2, 2, 4)."""
    ordered = sorted(
        rows,
        key=lambda r: (
            -int(r.get("points", 0)),
            int(r.get("number") or 10**9),
            str(r.get("name", "")).casefold(),
        ),
    )
    out = []
    previous = None
    rank = 0
    for index, row in enumerate(ordered, 1):
        points = int(row.get("points", 0))
        if points != previous:
            rank = index
            previous = points
        item = dict(row)
        item["rank"] = rank
        out.append(item)
    return out


def points_for_place(rules: dict, place: int) -> int:
    return int(rules.get("places", {}).get(str(place), 0))


def ordinal(n: int) -> str:
    """1 -> 1st, 2 -> 2nd, 3 -> 3rd, 11 -> 11th."""
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return "{}{}".format(n, suffix)
