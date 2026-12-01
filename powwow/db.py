"""SQLite storage: schema, connections and the single-writer transaction helper."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from . import core, payments

SCHEMA_VERSION = 1

# The ways this event accepts payment. Powwow Hub is one event, not a set of
# organizations, so a method belongs to the event itself: one row per method,
# replaced in place. ``handle`` is the account or address a payer sends to,
# ``amount`` an optional preset (coin units for MazaCoin and Bitcoin, AVAX for
# MAZA-S; US dollars for USDC, PayPal, Cash App and Venmo), ``enabled``
# whether the public pages offer it. payments.py turns a row into the exact
# string a payment QR code encodes; the method list comes from there, so the
# table's CHECK and every list in the app share one order.
_PAYMENT_METHODS_SQL = ", ".join("'{}'".format(m) for m in payments.PAYMENT_METHODS)

PAYMENT_METHODS_DDL = (
    "CREATE TABLE IF NOT EXISTS payment_methods ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "method TEXT NOT NULL CHECK (method IN (" + _PAYMENT_METHODS_SQL + ")), "
    "handle TEXT NOT NULL, "
    "label TEXT NOT NULL DEFAULT '', "
    "amount TEXT NOT NULL DEFAULT '', "
    "enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)), "
    "created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL, "
    "UNIQUE (method));"
)

# The points ledger, in one place: SCHEMA creates it and _migrate_ledger()
# rebuilds it on a database written before drum groups existed (SQLite cannot
# change a CHECK constraint in place). subject_type is the only rule that ever
# widens, so the rest of the table is copied to the rebuilt one unchanged.
LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type TEXT NOT NULL CHECK (subject_type IN ('dancer', 'royalty', 'drum_group')),
    subject_id  INTEGER NOT NULL,
    session_id  INTEGER REFERENCES sessions(id),
    points      INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    reverses_id INTEGER REFERENCES ledger(id),
    created_at  TEXT NOT NULL,
    created_by  TEXT NOT NULL DEFAULT 'staff'
);
"""

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    name        TEXT NOT NULL,
    location    TEXT NOT NULL DEFAULT '',
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    tz          TEXT NOT NULL,
    rules_json  TEXT NOT NULL,
    pin_salt    TEXT NOT NULL,
    pin_hash    TEXT NOT NULL,
    pin_iters   INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,
    date        TEXT NOT NULL,
    grand_entry TEXT NOT NULL,
    notes       TEXT NOT NULL DEFAULT '',
    archived    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    division   TEXT NOT NULL,
    age_group  TEXT NOT NULL,
    style      TEXT NOT NULL,
    name       TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dancers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    number      INTEGER NOT NULL UNIQUE,
    first_name  TEXT NOT NULL,
    last_name   TEXT NOT NULL,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    affiliation TEXT NOT NULL DEFAULT '',
    phone       TEXT NOT NULL DEFAULT '',
    token       TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'withdrawn')),
    created_by  TEXT NOT NULL DEFAULT 'self'
                CHECK (created_by IN ('self', 'staff')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkins (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    dancer_id  INTEGER NOT NULL REFERENCES dancers(id),
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    checked_at TEXT NOT NULL,
    forced     INTEGER NOT NULL DEFAULT 0,
    ledger_id  INTEGER REFERENCES ledger(id),
    UNIQUE (dancer_id, session_id)
);
"""
    + LEDGER_DDL
    + """
CREATE INDEX IF NOT EXISTS ledger_subject ON ledger (subject_type, subject_id);
CREATE INDEX IF NOT EXISTS ledger_session ON ledger (session_id);

CREATE TABLE IF NOT EXISTS royalty (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    number     INTEGER,
    name       TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    division   TEXT NOT NULL DEFAULT '',
    notes      TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'withdrawn')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campsites (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT NOT NULL UNIQUE,
    lead_name      TEXT NOT NULL,
    phone          TEXT NOT NULL,
    party_size     INTEGER NOT NULL,
    unit_type      TEXT NOT NULL
                   CHECK (unit_type IN ('tent', 'rv', 'tipi', 'van', 'other')),
    unit_detail    TEXT NOT NULL DEFAULT '',
    power          INTEGER NOT NULL DEFAULT 0,
    arrival_date   TEXT NOT NULL,
    notes          TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'registered'
                   CHECK (status IN ('registered', 'checked_in', 'departed', 'cancelled')),
    spot           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    checked_in_at  TEXT,
    checked_out_at TEXT
);

CREATE TABLE IF NOT EXISTS vendors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    contact_name    TEXT NOT NULL,
    phone           TEXT NOT NULL,
    vendor_type     TEXT NOT NULL
                    CHECK (vendor_type IN ('food', 'jewelry', 'art', 'clothing', 'music', 'info', 'other')),
    goods           TEXT NOT NULL DEFAULT '',
    spaces          INTEGER NOT NULL DEFAULT 1 CHECK (spaces BETWEEN 1 AND 10),
    booth_detail    TEXT NOT NULL DEFAULT '',
    power           INTEGER NOT NULL DEFAULT 0,
    arrival_date    TEXT NOT NULL,
    notes           TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'registered'
                    CHECK (status IN ('registered', 'checked_in', 'departed', 'cancelled')),
    booth           TEXT NOT NULL DEFAULT '',
    created_by      TEXT NOT NULL DEFAULT 'self'
                    CHECK (created_by IN ('self', 'staff')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    checked_in_at   TEXT,
    checked_out_at  TEXT
);

CREATE TABLE IF NOT EXISTS drum_groups (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL,
    contact_name   TEXT NOT NULL,
    phone          TEXT NOT NULL,
    group_size     INTEGER NOT NULL DEFAULT 1 CHECK (group_size BETWEEN 1 AND 40),
    drums          INTEGER NOT NULL DEFAULT 1 CHECK (drums BETWEEN 1 AND 10),
    notes          TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'registered'
                   CHECK (status IN ('registered', 'checked_in', 'departed', 'cancelled')),
    drum           TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT 'self'
                   CHECK (created_by IN ('self', 'staff')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    checked_in_at  TEXT,
    checked_out_at TEXT
);

-- One row per drum group per Grand Entry: the group is checked in whole, so
-- there is no member column here. Member-level points, if they are ever
-- wanted, add rows beside this one and leave a group's own total untouched.
CREATE TABLE IF NOT EXISTS drum_checkins (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    drum_group_id INTEGER NOT NULL REFERENCES drum_groups(id),
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    checked_at    TEXT NOT NULL,
    ledger_id     INTEGER REFERENCES ledger(id),
    UNIQUE (drum_group_id, session_id)
);
CREATE INDEX IF NOT EXISTS drum_checkins_session ON drum_checkins (session_id);

"""
    + PAYMENT_METHODS_DDL
    + """
CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT NOT NULL,
    actor  TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
"""
)


class Database:
    """One SQLite file. Reads run in autocommit; every write goes through
    write(), which holds a process-wide lock and an IMMEDIATE transaction so
    number allocation and ledger updates are serialised."""

    def __init__(self, path: str) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.write_lock = threading.Lock()
        self._local = threading.local()
        self.init()

    # -- connections -------------------------------------------------------- #

    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        with self.write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    # -- schema ------------------------------------------------------------- #

    def init(self) -> None:
        conn = self.connect()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            raise SystemExit(
                "database schema version {} is newer than this app understands ({})".format(
                    version, SCHEMA_VERSION
                )
            )
        with self.write_lock:
            conn.executescript(SCHEMA)
            self._migrate_ledger(conn)
            conn.execute("PRAGMA user_version = {}".format(SCHEMA_VERSION))

    def _migrate_ledger(self, conn: sqlite3.Connection) -> None:
        """Widen ledger.subject_type for drum groups on an older database.

        A table added after a database exists is created by the IF NOT EXISTS
        part of SCHEMA, as vendors were. A CHECK constraint cannot be changed
        that way, so this follows SQLite's own table-rebuild procedure: the
        rows are copied into a table with the wider rule, the old table is
        dropped and the new one takes its name. Ids and values are unchanged,
        and the indexes are put back with the table.
        """
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'ledger'"
        ).fetchone()
        if row is None or "drum_group" in (row["sql"] or ""):
            return
        columns = (
            "id, subject_type, subject_id, session_id, points, reason, note, "
            "reverses_id, created_at, created_by"
        )
        rebuilt = LEDGER_DDL.replace(
            "CREATE TABLE IF NOT EXISTS ledger", "CREATE TABLE ledger_rebuilt", 1
        )
        # A parent table cannot be dropped while foreign keys are enforced, and
        # the pragma cannot change inside a transaction: turn it off first.
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(rebuilt)
            conn.execute(
                "INSERT INTO ledger_rebuilt ({}) SELECT {} FROM ledger".format(columns, columns)
            )
            conn.execute("DROP TABLE ledger")
            conn.execute("ALTER TABLE ledger_rebuilt RENAME TO ledger")
            conn.execute("CREATE INDEX IF NOT EXISTS ledger_subject ON ledger (subject_type, subject_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS ledger_session ON ledger (session_id)")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    # -- tiny helpers ------------------------------------------------------- #

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row:
        return self.connect().execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple = ()) -> list:
        return self.connect().execute(sql, params).fetchall()

    def meta_get(self, key: str):
        row = self.one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else None

    def meta_set(self, key: str, value: str) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def meta_delete(self, key: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    # -- payment methods (the event's own) ---------------------------------- #

    def list_payment_methods(self) -> list:
        """The ways this event accepts payment, in the one order they are shown."""
        rows = self.all(
            "SELECT method, handle, label, amount, enabled FROM payment_methods"
        )
        order = {method: index for index, method in enumerate(payments.PAYMENT_METHODS)}
        rows = sorted(rows, key=lambda row: order.get(row["method"], len(order)))
        return [payments.method_row(row) for row in rows]

    def set_payment_method(self, method: str, handle: str, label: str = "",
                           amount: str = "", enabled: bool = True,
                           now: Optional[str] = None) -> dict:
        """Add a method, or replace the one already saved under that name.

        One row per method: saving the same method again updates it, so a page
        never shows two PayPal entries. The handle and the amount are validated
        here, by the module that builds the payload, so no row can hold a value
        a wallet would refuse: a method that cannot make a real code must never
        be stored.
        """
        now = now or core.utc_now_iso()
        method = payments.validate_method(method)
        handle = payments.validate_handle(method, handle)
        if method in ("maza_s", "usdc"):
            # A chain amount, kept as given: the caller has already built the
            # payload, which validates it (native wei for MAZA-S, the token's
            # decimals for USDC).
            amount = str(amount or "")
        else:
            amount = payments.validate_amount(amount)
        label = (label or "").strip() if isinstance(label, str) else ""
        if len(label) > payments.LABEL_MAX:
            raise payments.ApiError(400, "bad_label", "A label is {} characters or fewer.".format(payments.LABEL_MAX))
        with self.write() as conn:
            conn.execute(
                "INSERT INTO payment_methods (method, handle, label, amount, enabled, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(method) DO UPDATE SET handle = excluded.handle, "
                "label = excluded.label, amount = excluded.amount, enabled = excluded.enabled, "
                "updated_at = excluded.updated_at",
                (method, handle, label, amount, 1 if enabled else 0, now, now),
            )
        row = self.one("SELECT method, handle, label, amount, enabled FROM payment_methods "
                       "WHERE method = ?", (method,))
        return payments.method_row(row)

    def delete_payment_method(self, method_or_id) -> bool:
        """Remove a method by its name or its row id; True when a row went."""
        if isinstance(method_or_id, bool):
            return False
        if isinstance(method_or_id, int):
            sql, param = "DELETE FROM payment_methods WHERE id = ?", (method_or_id,)
        elif isinstance(method_or_id, str) and method_or_id in payments.PAYMENT_METHODS:
            sql, param = "DELETE FROM payment_methods WHERE method = ?", (method_or_id,)
        else:
            return False
        with self.write() as conn:
            return conn.execute(sql, param).rowcount > 0
