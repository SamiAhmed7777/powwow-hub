"""End-to-end tests of the HTTP layer through App.handle() plus a real socket."""
import contextlib
import http.client
import io
import json
import pathlib
import re
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import PIN, SETUP_KEY, call, make_app  # noqa: E402

from powwow import api, core, db  # noqa: E402
from powwow.api import DRAIN_SECONDS, MAX_BODY_BYTES, serve  # noqa: E402

PEER = "203.0.113.9"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app, self.clock = make_app(self._tmp.name)
        patcher = mock.patch.object(core, "PIN_ITERATIONS", 1000)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.token = None

    def call(self, method, path, body=None, token=None, peer=PEER, headers=None, raw=None):
        return call(self.app, method, path, body=body, token=token, peer=peer, headers=headers, raw=raw)

    def ok(self, method, path, body=None, token=None, **kw):
        status, data, _ = self.call(method, path, body=body, token=token, **kw)
        self.assertLess(status, 300, data)
        return data

    def err(self, status, code, method, path, body=None, token=None, **kw):
        got, data, resp = self.call(method, path, body=body, token=token, **kw)
        self.assertEqual(got, status, data)
        self.assertEqual(data["error"]["code"], code, data)
        return data, resp

    def setup_event(self, **over):
        body = {
            "setup_key": SETUP_KEY,
            "name": "Eagle Creek Pow Wow",
            "location": "Fairgrounds",
            "start_date": "2026-08-14",
            "end_date": "2026-08-16",
            "tz": "America/Denver",
            "pin": PIN,
        }
        body.update(over)
        return self.call("POST", "/api/setup", body, peer="127.0.0.1")

    def ready(self, **over):
        status, data, _ = self.setup_event(**over)
        self.assertEqual(status, 201, data)
        self.token = self.login()
        return self.token

    def login(self, pin=PIN, peer="198.51.100.7"):
        status, data, _ = self.call("POST", "/api/staff/session", {"pin": pin}, peer=peer)
        self.assertEqual(status, 200, data)
        return data["token"]

    def register(self, first="Maria", last="Two Rivers", category_id=1, phone="4065550100", **over):
        body = {"first_name": first, "last_name": last, "category_id": category_id, "phone": phone}
        body.update(over)
        status, data, _ = self.call("POST", "/api/dancers", body)
        self.assertEqual(status, 201, data)
        return data["dancer"]

    def campsite(self, **over):
        body = {"lead_name": "John Bear", "phone": "4065550199", "party_size": 4, "unit_type": "rv", "arrival_date": "2026-08-14"}
        body.update(over)
        status, data, _ = self.call("POST", "/api/campsites", body)
        self.assertEqual(status, 201, data)
        return data["campsite"]

    def vendor(self, **over):
        body = {
            "name": "Eagle Feather Trading",
            "contact_name": "Ada White",
            "phone": "4065550177",
            "vendor_type": "food",
            "arrival_date": "2026-08-14",
        }
        body.update(over)
        status, data, _ = self.call("POST", "/api/vendors", body)
        self.assertEqual(status, 201, data)
        return data["vendor"]

    def drum_group(self, **over):
        body = {
            "name": "Eagle Creek Singers",
            "contact_name": "Ada White",
            "phone": "4065550177",
            "group_size": 12,
            "drums": 2,
        }
        body.update(over)
        status, data, _ = self.call("POST", "/api/drum-groups", body)
        self.assertEqual(status, 201, data)
        return data["drum_group"]

    def checkin(self, dancer_id, session_id=1, force=None, token=None):
        body = {"dancer_id": dancer_id, "session_id": session_id}
        if force is not None:
            body["force"] = force
        return self.call("POST", "/api/staff/checkins", body, token=token or self.token)


class TestSetupAndBootstrap(Base):
    def test_health_before_setup(self):
        data = self.ok("GET", "/api/health")
        self.assertEqual(
            data, {"ok": True, "app": "Powwow Hub", "version": "1.0.1", "setup_required": True, "build": api.BUILD}
        )

    def test_bootstrap_before_setup(self):
        data = self.ok("GET", "/api/bootstrap")
        self.assertTrue(data["setup_required"])
        self.assertEqual(data["now"], "2026-08-14T18:30:00Z")

    def test_setup_rejects_wrong_or_missing_key(self):
        self.err(403, "bad_setup_key", "POST", "/api/setup", {"name": "X", "start_date": "2026-08-14", "end_date": "2026-08-15", "tz": "America/Denver", "pin": PIN, "setup_key": "zzzz"})
        self.err(403, "bad_setup_key", "POST", "/api/setup", {"name": "X", "start_date": "2026-08-14", "end_date": "2026-08-15", "tz": "America/Denver", "pin": PIN})

    def test_setup_rejects_bad_input(self):
        base = {"setup_key": SETUP_KEY, "name": "X", "start_date": "2026-08-14", "end_date": "2026-08-15", "pin": PIN}
        self.err(400, "invalid", "POST", "/api/setup", dict(base, tz="Nowhere/Land"))
        self.err(400, "missing", "POST", "/api/setup", {k: v for k, v in base.items() if k != "name"})
        self.err(400, "invalid", "POST", "/api/setup", dict(base, tz="UTC", pin="12"))
        self.err(400, "out_of_range", "POST", "/api/setup", dict(base, tz="UTC", start_date="2026-01-01", end_date="2026-02-01"))

    def test_setup_seeds_schedule_and_categories(self):
        data = self.ok("POST", "/api/setup", {
            "setup_key": SETUP_KEY, "name": "Eagle Creek", "location": "Fairgrounds", "start_date": "2026-08-14",
            "end_date": "2026-08-16", "tz": "America/Denver", "pin": PIN,
        }, peer="127.0.0.1")
        self.assertEqual(data, {"ok": True})
        self.assertIsNone(self.app.db.meta_get("setup_key"))
        self.assertIsNone(self.app.setup_key_hint())
        ev = self.app.get_event()
        self.assertEqual((ev["name"], ev["start_date"], ev["tz"]), ("Eagle Creek", "2026-08-14", "America/Denver"))
        self.assertNotEqual(ev["pin_hash"], PIN)
        self.assertEqual(len(self.app.list_sessions()), 6)
        self.assertEqual(len(self.app.list_categories()), 45)
        names = [c["name"] for c in self.ok("GET", "/api/bootstrap")["categories"]]
        self.assertIn("Adult Men's Chicken Dance", names)
        self.assertIn("Adult Women's Specials", names)

    def test_setup_twice_conflicts(self):
        self.ready()
        self.err(409, "already_setup", "POST", "/api/setup", {
            "setup_key": SETUP_KEY, "name": "Again", "start_date": "2026-08-14", "end_date": "2026-08-15", "tz": "UTC", "pin": PIN,
        }, peer="127.0.0.1")

    def test_bootstrap_after_setup(self):
        self.ready()
        data = self.ok("GET", "/api/bootstrap")
        self.assertFalse(data["setup_required"])
        self.assertEqual(data["event"]["name"], "Eagle Creek Pow Wow")
        self.assertEqual(data["active_session_id"], 1)
        first = data["sessions"][0]
        self.assertEqual((first["label"], first["date"], first["grand_entry"]), ("Afternoon Session", "2026-08-14", "13:00"))
        self.assertEqual(first["status"], "checkin_open")
        self.assertEqual(first["checkin_opens_at"], "2026-08-14T17:00:00Z")
        self.assertEqual(first["starts_at"], "2026-08-14T19:00:00Z")
        self.assertEqual(first["checkin_closes_at"], "2026-08-14T20:00:00Z")
        self.assertEqual(data["sessions"][1]["status"], "upcoming")
        self.assertEqual(data["categories"][0]["name"], "Golden Age Men's Northern Traditional")
        self.assertEqual(data["royalty"], [])
        self.assertEqual(data["rules"], core.DEFAULT_RULES)

    def test_open_mode_and_fixed_key(self):
        app, _ = make_app(self._tmp.name + "/open", setup_key="open")
        self.assertEqual(app.setup_key_hint(), "open")
        status, data, _ = call(app, "POST", "/api/setup", {"name": "Open", "start_date": "2026-08-14", "end_date": "2026-08-14", "tz": "UTC", "pin": PIN}, peer="127.0.0.1")
        self.assertEqual(status, 201, data)
        app2, _ = make_app(self._tmp.name + "/fixed", setup_key="wxyz-wxyz-wxyz")
        self.assertEqual(app2.setup_key_hint(), "wxyz-wxyz-wxyz")
        status, data, _ = call(app2, "POST", "/api/setup", {"name": "Fixed", "start_date": "2026-08-14", "end_date": "2026-08-14", "tz": "UTC", "pin": PIN, "setup_key": "WXYZ WXYZ WXYZ"}, peer="127.0.0.1")
        self.assertEqual(status, 201, data)

    def test_generated_key_is_minted_once(self):
        app, _ = make_app(self._tmp.name + "/gen", setup_key=None)
        hint = app.setup_key_hint()
        self.assertRegex(hint, r"^[A-Z2-9]{4}(-[A-Z2-9]{4}){2}$")
        app_again, _ = make_app(self._tmp.name + "/gen", setup_key=None)
        self.assertEqual(app_again.setup_key_hint(), hint)


class TestStaffAuth(Base):
    def test_staff_routes_need_a_valid_token(self):
        self.ready()
        self.err(401, "unauthorized", "GET", "/api/staff/summary")
        self.err(401, "unauthorized", "GET", "/api/staff/summary", token="bogus")
        resp = self.call("GET", "/api/staff/summary")[2]
        self.assertEqual(resp.headers["WWW-Authenticate"], 'Bearer realm="staff"')

    def test_wrong_pin_is_rejected(self):
        self.ready()
        self.err(401, "bad_pin", "POST", "/api/staff/session", {"pin": "0000"}, peer="198.51.100.7")
        self.err(400, "invalid", "POST", "/api/staff/session", {"pin": "abc"}, peer="198.51.100.7")

    def test_login_is_rate_limited_per_address(self):
        self.setup_event()
        peer = "198.51.100.7"
        for _ in range(8):
            self.err(401, "bad_pin", "POST", "/api/staff/session", {"pin": "0000"}, peer=peer)
        data, resp = self.err(429, "rate_limited", "POST", "/api/staff/session", {"pin": "0000"}, peer=peer)
        self.assertIn("retry_after", data["error"])
        self.assertEqual(resp.headers["Retry-After"], str(data["error"]["retry_after"]))
        # the correct PIN does not bypass the limit from that address
        self.err(429, "rate_limited", "POST", "/api/staff/session", {"pin": PIN}, peer=peer)
        # another address is unaffected
        self.login(peer="198.51.100.8")

    def test_login_logout_and_expiry(self):
        self.setup_event()
        token = self.login()
        self.assertIn("dancers", self.ok("GET", "/api/staff/summary", token=token))
        self.assertEqual(self.ok("DELETE", "/api/staff/session", token=token), {"ok": True})
        self.err(401, "unauthorized", "GET", "/api/staff/summary", token=token)
        token = self.login()
        self.app.staff_sessions[token] = time.monotonic() - 1
        self.err(401, "session_expired", "GET", "/api/staff/summary", token=token)


class TestDancerRegistration(Base):
    def test_registration_assigns_sequential_numbers(self):
        self.ready()
        a = self.register()
        b = self.register("John", "Bear")
        self.assertEqual((a["number"], b["number"]), (1, 2))
        self.assertEqual(a["category"]["name"], "Golden Age Men's Northern Traditional")
        self.assertEqual(a["status"], "active")
        self.assertEqual(a["points"], 0)
        self.assertGreaterEqual(len(a["token"]), 24)
        self.assertEqual(a["phone"], "4065550100")
        self.assertEqual(a["name"], "Maria Two Rivers")

    def test_registration_validation(self):
        self.ready()
        self.err(400, "missing", "POST", "/api/dancers", {"last_name": "Bear", "category_id": 1})
        self.err(400, "invalid", "POST", "/api/dancers", {"first_name": "A", "last_name": "Bear", "category_id": 999})
        self.err(400, "missing", "POST", "/api/dancers", {"first_name": "A", "last_name": "Bear"})
        self.err(400, "invalid", "POST", "/api/dancers", {"first_name": "A", "last_name": "Bear", "category_id": 1, "phone": "12"})
        self.err(400, "invalid", "POST", "/api/dancers", {"first_name": "A\x00", "last_name": "Bear", "category_id": 1})
        self.err(400, "too_long", "POST", "/api/dancers", {"first_name": "A" * 61, "last_name": "Bear", "category_id": 1})

    def test_public_profile_hides_phone_and_token(self):
        self.ready()
        dancer = self.register()
        public = self.ok("GET", "/api/dancers/{}".format(dancer["id"]))["dancer"]
        self.assertNotIn("phone", public)
        self.assertNotIn("token", public)
        self.assertEqual(public["number"], 1)
        self.assertEqual(public["rank"], 1)
        self.err(404, "not_found", "GET", "/api/dancers/999")

    def test_pass_needs_matching_token(self):
        self.ready()
        dancer = self.register()
        path = "/api/dancers/{}/pass".format(dancer["id"])
        self.err(401, "unauthorized", "GET", path)
        self.err(403, "forbidden", "GET", path, token="wrong")
        data = self.ok("GET", path, token=dancer["token"])
        self.assertEqual(data["dancer"]["token"], dancer["token"])
        self.assertEqual(data["points"], [])

    def test_pass_update_and_withdraw(self):
        self.ready()
        dancer = self.register()
        path = "/api/dancers/{}".format(dancer["id"])
        data = self.ok("PATCH", path, {"category_id": 5, "affiliation": "Northern Cheyenne"}, token=dancer["token"])
        self.assertEqual(data["dancer"]["category"]["id"], 5)
        self.err(403, "forbidden", "PATCH", path, {"category_id": 5}, token="wrong")
        self.err(400, "invalid", "PATCH", path, {}, token=dancer["token"])
        self.assertEqual(self.ok("DELETE", path, token=dancer["token"]), {"ok": True})
        self.err(409, "withdrawn", "DELETE", path, token=dancer["token"])
        self.err(409, "withdrawn", "PATCH", path, {"affiliation": "x"}, token=dancer["token"])
        staff = self.ok("GET", "/api/staff/dancers", token=self.token)
        self.assertEqual(staff["dancers"][0]["status"], "withdrawn")

    def test_lookup_by_number_and_phone(self):
        self.ready()
        dancer = self.register()
        found = self.ok("POST", "/api/dancers/lookup", {"number": 1, "phone_last4": "0100"})
        self.assertEqual(found["dancer"]["token"], dancer["token"])
        self.err(404, "not_found", "POST", "/api/dancers/lookup", {"number": 1, "phone_last4": "9999"})
        self.err(400, "invalid", "POST", "/api/dancers/lookup", {"number": 1, "phone_last4": "abc"})
        self.err(400, "missing", "POST", "/api/dancers/lookup", {"phone_last4": "0100"})

    def test_registration_rate_limit(self):
        self.ready()
        for _ in range(60):
            self.app.rate.hit("post:{}".format(PEER), 60, 60)
        data, resp = self.err(429, "rate_limited", "POST", "/api/dancers", {"first_name": "A", "last_name": "B", "category_id": 1})
        self.assertTrue(resp.headers["Retry-After"].isdigit())

    def test_bad_bodies_and_routes(self):
        self.ready()
        self.err(400, "bad_json", "POST", "/api/dancers", raw=b"{nope")
        self.err(400, "bad_json", "POST", "/api/dancers", raw=b"[1,2]")
        self.err(400, "bad_json", "POST", "/api/dancers", raw=b'{"a": NaN}')
        _, resp = self.err(405, "method_not_allowed", "PUT", "/api/dancers")
        self.assertEqual(resp.headers["Allow"], "POST")
        self.err(404, "not_found", "GET", "/api/nope")

    def test_staff_create_with_number(self):
        self.ready()
        dancer = self.ok("POST", "/api/staff/dancers", {"first_name": "Staff", "last_name": "Added", "category_id": 2, "number": 50}, token=self.token)["dancer"]
        self.assertEqual(dancer["number"], 50)
        self.err(409, "number_taken", "POST", "/api/staff/dancers", {"first_name": "Again", "last_name": "Added", "category_id": 2, "number": 50}, token=self.token)
        auto = self.ok("POST", "/api/staff/dancers", {"first_name": "Auto", "last_name": "Number", "category_id": 2}, token=self.token)["dancer"]
        self.assertEqual(auto["number"], 51)

    def test_staff_edit_dancer(self):
        self.ready()
        dancer = self.register()
        path = "/api/staff/dancers/{}".format(dancer["id"])
        data = self.ok("PATCH", path, {"status": "withdrawn", "first_name": "Ana"}, token=self.token)
        self.assertEqual(data["dancer"]["status"], "withdrawn")
        self.assertEqual(data["dancer"]["first_name"], "Ana")
        self.err(400, "invalid", "PATCH", path, {"status": "ghost"}, token=self.token)
        self.err(400, "invalid", "PATCH", path, {}, token=self.token)
        self.err(404, "not_found", "PATCH", "/api/staff/dancers/999", {"status": "active"}, token=self.token)


class TestCheckin(Base):
    def setUp(self):
        super().setUp()
        self.ready()
        self.a = self.register("Maria", "Two Rivers")
        self.b = self.register("John", "Bear", category_id=2)

    def test_checkin_outside_window_is_rejected(self):
        self.clock.set(2026, 8, 14, 15, 0)
        data, _ = self.err(409, "outside_window", "POST", "/api/staff/checkins", {"dancer_id": 1, "session_id": 1}, token=self.token)
        self.assertEqual(data["error"]["opens_at"], "2026-08-14T17:00:00Z")
        self.assertEqual(data["error"]["session_status"], "upcoming")

    def test_forced_checkin_outside_window(self):
        self.clock.set(2026, 8, 14, 15, 0)
        data = self.ok("POST", "/api/staff/checkins", {"dancer_id": 1, "session_id": 1, "force": True}, token=self.token)
        self.assertEqual(data["points_awarded"], 5)
        self.assertTrue(data["checkin"]["forced"])
        self.assertEqual(data["dancer"]["points"], 5)

    def test_checkin_in_window_and_after_close(self):
        status, data, _ = self.checkin(1)
        self.assertEqual(status, 201, data)
        self.assertEqual(data["points_awarded"], 5)
        self.assertEqual(data["checkin"]["checked_at"], "2026-08-14T18:30:00Z")
        self.clock.set(2026, 8, 14, 20, 30)  # after the window closes
        self.err(409, "outside_window", "POST", "/api/staff/checkins", {"dancer_id": 2, "session_id": 1}, token=self.token)
        data = self.ok("POST", "/api/staff/checkins", {"dancer_id": 2, "session_id": 1, "force": True}, token=self.token)
        self.assertEqual(data["points_awarded"], 5)

    def test_duplicate_checkin_conflicts(self):
        self.checkin(1)
        self.err(409, "already_checked_in", "POST", "/api/staff/checkins", {"dancer_id": 1, "session_id": 1}, token=self.token)
        # another session is a separate check-in
        self.assertEqual(self.checkin(1, session_id=2, force=True)[0], 201)

    def test_undo_reverses_points(self):
        self.checkin(1)
        dancer = self.ok("GET", "/api/dancers/1")["dancer"]
        self.assertEqual(dancer["points"], 5)
        self.assertEqual(len(dancer["checkins"]), 1)
        data = self.ok("DELETE", "/api/staff/checkins/1/1", token=self.token)
        self.assertEqual(data, {"ok": True, "points_reversed": -5})
        dancer = self.ok("GET", "/api/dancers/1")["dancer"]
        self.assertEqual(dancer["points"], 0)
        self.assertEqual(dancer["checkins"], [])
        entries = self.ok("GET", "/api/dancers/1/points")["entries"]
        self.assertEqual([e["points"] for e in entries], [-5, 5])
        self.assertTrue(entries[1]["reversed"])
        self.assertEqual(entries[0]["reverses_id"], entries[1]["id"])
        self.err(404, "not_found", "DELETE", "/api/staff/checkins/1/1", token=self.token)
        # check in again afterwards: new points, new check-in
        self.assertEqual(self.checkin(1)[1]["dancer"]["points"], 5)

    def test_withdrawn_or_missing_subjects(self):
        self.ok("PATCH", "/api/staff/dancers/1", {"status": "withdrawn"}, token=self.token)
        self.err(409, "withdrawn", "POST", "/api/staff/checkins", {"dancer_id": 1, "session_id": 1}, token=self.token)
        self.err(404, "not_found", "POST", "/api/staff/checkins", {"dancer_id": 999, "session_id": 1}, token=self.token)
        self.err(404, "not_found", "POST", "/api/staff/checkins", {"dancer_id": 2, "session_id": 999}, token=self.token)
        self.err(400, "missing", "POST", "/api/staff/checkins", {"dancer_id": 2}, token=self.token)
        self.err(400, "invalid", "POST", "/api/staff/checkins", {"dancer_id": 2, "session_id": 1, "force": "yes"}, token=self.token)

    def test_zero_checkin_points_are_allowed(self):
        self.ok("PATCH", "/api/staff/event", {"rules": dict(core.DEFAULT_RULES, checkin=0)}, token=self.token)
        data = self.checkin(1)[1]
        self.assertEqual(data["points_awarded"], 0)
        self.assertEqual(data["dancer"]["points"], 0)

    def test_recent_checkins_and_single_dancer(self):
        self.checkin(1)
        self.clock.set(2026, 8, 14, 18, 31)
        self.checkin(2)
        data = self.ok("GET", "/api/staff/checkins?session_id=1", token=self.token)
        self.assertEqual([(c["number"], c["name"]) for c in data["checkins"]], [(2, "John Bear"), (1, "Maria Two Rivers")])
        self.assertEqual(data["checkins"][0]["checked_at"], "2026-08-14T18:31:00Z")
        self.assertEqual(self.ok("GET", "/api/staff/checkins?session_id=2", token=self.token)["checkins"], [])
        self.err(404, "not_found", "GET", "/api/staff/checkins?session_id=999", token=self.token)
        self.err(400, "missing", "GET", "/api/staff/checkins", token=self.token)
        one = self.ok("GET", "/api/staff/dancers/1", token=self.token)
        self.assertEqual(one["dancer"]["phone"], "4065550100")
        self.assertEqual([e["reason"] for e in one["points"]], ["checkin"])
        self.err(404, "not_found", "GET", "/api/staff/dancers/999", token=self.token)

    def test_roster_and_summary(self):
        self.checkin(1)
        data = self.ok("GET", "/api/staff/dancers?session_id=1", token=self.token)
        by_id = {d["id"]: d for d in data["dancers"]}
        self.assertTrue(by_id[1]["checked_in"])
        self.assertFalse(by_id[2]["checked_in"])
        self.assertEqual(by_id[1]["phone"], "4065550100")
        self.assertEqual(len(self.ok("GET", "/api/staff/dancers?q=john", token=self.token)["dancers"]), 1)
        self.assertEqual(self.ok("GET", "/api/staff/dancers?q=zzz", token=self.token)["dancers"], [])
        self.err(400, "invalid", "GET", "/api/staff/dancers?session_id=abc", token=self.token)
        self.err(404, "not_found", "GET", "/api/staff/dancers?session_id=999", token=self.token)
        self.err(400, "invalid", "GET", "/api/staff/dancers?status=ghost", token=self.token)
        summary = self.ok("GET", "/api/staff/summary", token=self.token)
        self.assertEqual(summary["active_session_id"], 1)
        self.assertEqual(summary["dancers"], {"active": 2, "withdrawn": 0, "checked_in": 1})


class TestPoints(Base):
    def setUp(self):
        super().setUp()
        self.ready()
        self.a = self.register("Maria", "Two Rivers")
        self.b = self.register("John", "Bear", category_id=2)

    def points(self, **body):
        body.setdefault("subject_type", "dancer")
        body.setdefault("subject_id", self.a["id"])
        return self.call("POST", "/api/staff/points", body, token=self.token)

    def test_place_points_feed_the_standings(self):
        status, data, _ = self.points(reason="place", points=5, session_id=1, note="1st")
        self.assertEqual(status, 201, data)
        self.assertEqual(data["entry"]["points"], 5)
        self.assertEqual(data["entry"]["session"]["label"], "Afternoon Session")
        self.assertFalse(data["entry"]["reversed"])
        self.points(subject_id=self.b["id"], reason="place", points=3, session_id=1)
        self.points(reason="manual", points=-2, note="correction")
        standings = self.ok("GET", "/api/standings")
        rows = {c["category"]["id"]: c["rows"] for c in standings["categories"]}
        self.assertEqual(rows[1][0]["points"], 3)
        self.assertEqual(rows[1][0]["rank"], 1)
        self.assertEqual(rows[2][0]["points"], 3)
        self.assertEqual(rows[2][0]["name"], "John Bear")

    def test_place_by_number_takes_points_from_rules(self):
        status, data, _ = self.points(place=1, session_id=1)
        self.assertEqual(status, 201, data)
        self.assertEqual((data["entry"]["points"], data["entry"]["reason"], data["entry"]["note"]), (5, "place", "1st place"))
        status, data, _ = self.points(place=2, session_id=2, note="drum 2")
        self.assertEqual((data["entry"]["points"], data["entry"]["note"]), (3, "drum 2"))
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": self.a["id"], "place": 4, "session_id": 1}, token=self.token)
        self.err(400, "out_of_range", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": self.a["id"], "place": 11}, token=self.token)
        self.err(400, "missing", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": self.a["id"], "place": 2}, token=self.token)

    def test_duplicate_place_is_rejected_until_reversed(self):
        self.points(reason="place", points=5, session_id=1)
        self.err(409, "duplicate_place", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": self.a["id"], "reason": "place", "points": 5, "session_id": 1}, token=self.token)
        entry = self.ok("GET", "/api/staff/points?subject_type=dancer&subject_id={}".format(self.a["id"]), token=self.token)["entries"][0]
        self.ok("DELETE", "/api/staff/points/{}".format(entry["id"]), token=self.token)
        status, data, _ = self.points(reason="place", points=5, session_id=1)
        self.assertEqual(status, 201, data)

    def test_points_validation(self):
        self.err(400, "missing", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": 1, "reason": "place"}, token=self.token)
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": 1, "reason": "checkin", "points": 5}, token=self.token)
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": 1, "reason": "manual", "points": 0}, token=self.token)
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": 1, "reason": "trophy", "points": 1}, token=self.token)
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "vendor", "subject_id": 1, "reason": "manual", "points": 1}, token=self.token)
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": 1, "reason": "manual", "points": 1, "session_id": 999}, token=self.token)
        self.err(404, "not_found", "POST", "/api/staff/points", {"subject_type": "royalty", "subject_id": 1, "reason": "manual", "points": 1}, token=self.token)
        self.ok("PATCH", "/api/staff/dancers/{}".format(self.b["id"]), {"status": "withdrawn"}, token=self.token)
        self.err(409, "withdrawn", "POST", "/api/staff/points", {"subject_type": "dancer", "subject_id": self.b["id"], "reason": "manual", "points": 1}, token=self.token)

    def test_void_creates_reversal_and_cannot_repeat(self):
        entry = self.points(reason="manual", points=4, note="typo")[1]["entry"]
        self.assertEqual(self.ok("DELETE", "/api/staff/points/{}".format(entry["id"]), token=self.token), {"ok": True})
        entries = self.ok("GET", "/api/dancers/{}/points".format(self.a["id"]))["entries"]
        self.assertEqual([e["points"] for e in entries], [-4, 4])
        self.assertTrue(entries[1]["reversed"])
        self.assertEqual(entries[0]["reverses_id"], entry["id"])
        self.err(409, "already_reversed", "DELETE", "/api/staff/points/{}".format(entry["id"]), token=self.token)
        self.err(409, "is_reversal", "DELETE", "/api/staff/points/{}".format(entries[0]["id"]), token=self.token)
        self.err(404, "not_found", "DELETE", "/api/staff/points/9999", token=self.token)
        self.assertEqual(self.ok("GET", "/api/dancers/{}".format(self.a["id"]))["dancer"]["points"], 0)

    def test_royalty_crud_points_and_standings(self):
        created = self.ok("POST", "/api/staff/royalty", {"name": "Sarah White", "title": "Princess", "division": "Junior"}, token=self.token)["royalty"]
        rid = created["id"]
        self.assertEqual(created["status"], "active")
        updated = self.ok("PATCH", "/api/staff/royalty/{}".format(rid), {"title": "Senior Princess", "number": 7}, token=self.token)["royalty"]
        self.assertEqual((updated["title"], updated["number"]), ("Senior Princess", 7))
        self.err(400, "missing", "POST", "/api/staff/royalty", {"title": "x"}, token=self.token)
        self.err(400, "invalid", "PATCH", "/api/staff/royalty/{}".format(rid), {}, token=self.token)
        self.err(404, "not_found", "PATCH", "/api/staff/royalty/999", {"title": "x"}, token=self.token)
        for reason, pts in (("attendance", 2), ("participation", 3)):
            status, data, _ = self.call("POST", "/api/staff/points", {"subject_type": "royalty", "subject_id": rid, "reason": reason, "points": pts, "session_id": 2}, token=self.token)
            self.assertEqual(status, 201, data)
        public = self.ok("GET", "/api/standings")["royalty"]
        self.assertEqual(public, [dict(updated, points=5, rank=1)])
        staff_list = self.ok("GET", "/api/staff/royalty", token=self.token)["royalty"]
        self.assertEqual((staff_list[0]["points"], staff_list[0]["rank"]), (5, 1))
        ledger = self.ok("GET", "/api/staff/points?subject_type=royalty&subject_id={}".format(rid), token=self.token)["entries"]
        self.assertEqual([e["reason"] for e in ledger], ["participation", "attendance"])
        self.ok("PATCH", "/api/staff/royalty/{}".format(rid), {"status": "withdrawn"}, token=self.token)
        self.assertEqual(self.ok("GET", "/api/standings")["royalty"], [])


class TestCampsites(Base):
    def test_registration_returns_code(self):
        self.ready()
        camp = self.campsite(power=True, unit_detail="30 ft")
        self.assertRegex(camp["code"], r"^[A-Z2-9]{6}$")
        self.assertEqual(camp["status"], "registered")
        self.assertTrue(camp["power"])
        self.assertEqual(camp["unit_detail"], "30 ft")
        self.assertEqual(camp["party_size"], 4)

    def test_registration_validation(self):
        self.ready()
        self.err(400, "missing", "POST", "/api/campsites", {"phone": "4065550199", "party_size": 2, "unit_type": "tent", "arrival_date": "2026-08-14"})
        self.err(400, "invalid", "POST", "/api/campsites", {"lead_name": "A", "phone": "4065550199", "party_size": 2, "unit_type": "castle", "arrival_date": "2026-08-14"})
        self.err(400, "out_of_range", "POST", "/api/campsites", {"lead_name": "A", "phone": "4065550199", "party_size": 0, "unit_type": "tent", "arrival_date": "2026-08-14"})
        self.err(400, "out_of_range", "POST", "/api/campsites", {"lead_name": "A", "phone": "4065550199", "party_size": 2, "unit_type": "tent", "arrival_date": "2026-08-20"})
        self.err(400, "missing", "POST", "/api/campsites", {"lead_name": "A", "party_size": 2, "unit_type": "tent", "arrival_date": "2026-08-14"})
        self.ok("POST", "/api/campsites", {"lead_name": "A B", "phone": "4065550199", "party_size": 2, "unit_type": "tent", "arrival_date": "2026-08-13"})  # day before is fine

    def test_lookup_by_code(self):
        self.ready()
        camp = self.campsite()
        self.assertEqual(self.ok("GET", "/api/campsites/" + camp["code"])["campsite"]["code"], camp["code"])
        self.err(404, "not_found", "GET", "/api/campsites/ZZZZZZ")
        self.err(404, "not_found", "GET", "/api/campsites/../etc")

    def test_lookup_by_code_is_throttled_per_address(self):
        # The code alone opens a registration (phone and notes included), so
        # guessing is rate limited while a busy ground sharing one address is not.
        self.ready()
        for _ in range(300):
            self.err(404, "not_found", "GET", "/api/campsites/ZZZZZZ")
        data, resp = self.err(429, "rate_limited", "GET", "/api/campsites/ZZZZZZ")
        self.assertEqual(resp.headers["Retry-After"], str(data["error"]["retry_after"]))
        # the limit covers the change routes too, from the same address
        self.err(429, "rate_limited", "PATCH", "/api/campsites/ZZZZZZ", {"party_size": 2})
        # another address is unaffected
        self.err(404, "not_found", "GET", "/api/campsites/ZZZZZZ", peer="198.51.100.4")

    def test_self_service_update_and_cancel(self):
        self.ready()
        camp = self.campsite()
        path = "/api/campsites/" + camp["code"]
        data = self.ok("PATCH", path, {"party_size": 6, "notes": "Late arrival"})
        self.assertEqual(data["campsite"]["party_size"], 6)
        self.assertEqual(data["campsite"]["lead_name"], "John Bear")
        self.err(400, "invalid", "PATCH", path, {"party_size": "six"})
        camp_id = self.app.db.one("SELECT id FROM campsites WHERE code = ?", (camp["code"],))["id"]
        self.ok("POST", "/api/staff/campsites/{}/checkin".format(camp_id), {"spot": "A12"}, token=self.token)
        self.err(409, "bad_state", "PATCH", path, {"party_size": 3})
        self.err(409, "bad_state", "POST", path + "/cancel")
        self.assertEqual(self.ok("GET", path)["campsite"]["status"], "checked_in")
        other = self.campsite(lead_name="Kim Fox")
        self.assertEqual(self.ok("POST", "/api/campsites/{}/cancel".format(other["code"])), {"ok": True})
        self.assertEqual(self.ok("GET", "/api/campsites/" + other["code"])["campsite"]["status"], "cancelled")

    def test_staff_transitions(self):
        self.ready()
        camp = self.campsite()
        camp_id = self.app.db.one("SELECT id FROM campsites WHERE code = ?", (camp["code"],))["id"]
        base = "/api/staff/campsites/{}".format(camp_id)
        self.err(409, "bad_state", "POST", base + "/checkout", token=self.token)
        data = self.ok("POST", base + "/checkin", {"spot": "B-7"}, token=self.token)
        self.assertEqual(data["campsite"]["status"], "checked_in")
        self.assertEqual(data["campsite"]["spot"], "B-7")
        self.assertEqual(data["campsite"]["checked_in_at"], "2026-08-14T18:30:00Z")
        self.err(409, "bad_state", "POST", base + "/checkin", token=self.token)
        self.assertEqual(self.ok("POST", base + "/checkout", token=self.token)["campsite"]["status"], "departed")
        self.assertEqual(self.ok("POST", base + "/reopen", token=self.token)["campsite"]["status"], "registered")
        self.assertIsNone(self.app.db.one("SELECT checked_in_at FROM campsites WHERE id = ?", (camp_id,))[0])
        self.assertEqual(self.ok("POST", base + "/checkin", token=self.token)["campsite"]["spot"], "B-7")
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)  # an occupied site leaves via checkout
        self.ok("POST", base + "/checkout", token=self.token)
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)
        self.assertEqual(self.ok("POST", base + "/reopen", token=self.token)["campsite"]["status"], "registered")
        self.assertEqual(self.ok("POST", base + "/cancel", token=self.token)["campsite"]["status"], "cancelled")
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)
        self.err(409, "bad_state", "PATCH", base, {"spot": "C1"}, token=self.token)
        self.assertEqual(self.ok("POST", base + "/reopen", token=self.token)["campsite"]["status"], "registered")
        self.err(404, "not_found", "POST", "/api/staff/campsites/999/checkin", token=self.token)

    def test_staff_list_and_edit(self):
        self.ready()
        a = self.campsite(lead_name="Ann Doe")
        b = self.campsite(lead_name="Bob Roe", arrival_date="2026-08-15")
        bid = self.app.db.one("SELECT id FROM campsites WHERE code = ?", (b["code"],))["id"]
        self.ok("POST", "/api/staff/campsites/{}/checkin".format(bid), token=self.token)
        everything = self.ok("GET", "/api/staff/campsites", token=self.token)["campsites"]
        self.assertEqual([c["code"] for c in everything], [a["code"], b["code"]])  # waiting first
        self.assertEqual(len(self.ok("GET", "/api/staff/campsites?status=checked_in", token=self.token)["campsites"]), 1)
        self.assertEqual(self.ok("GET", "/api/staff/campsites?q=" + a["code"], token=self.token)["campsites"][0]["lead_name"], "Ann Doe")
        self.assertEqual(self.ok("GET", "/api/staff/campsites?q=zzz", token=self.token)["campsites"], [])
        self.err(400, "invalid", "GET", "/api/staff/campsites?status=lost", token=self.token)
        aid = self.app.db.one("SELECT id FROM campsites WHERE code = ?", (a["code"],))["id"]
        data = self.ok("PATCH", "/api/staff/campsites/{}".format(aid), {"spot": "A1", "party_size": 9}, token=self.token)
        self.assertEqual((data["campsite"]["spot"], data["campsite"]["party_size"]), ("A1", 9))
        self.err(400, "invalid", "PATCH", "/api/staff/campsites/{}".format(aid), {}, token=self.token)
        self.err(404, "not_found", "PATCH", "/api/staff/campsites/999", {"spot": "A1"}, token=self.token)


class TestVendors(Base):
    def test_registration_returns_code(self):
        self.ready()
        vendor = self.vendor(power=True, spaces=2, goods="Fry bread and tacos", booth_detail="Trailer and canopy")
        self.assertRegex(vendor["code"], r"^[A-Z2-9]{6}$")
        self.assertEqual(vendor["status"], "registered")
        self.assertEqual(
            (vendor["name"], vendor["contact_name"], vendor["phone"]),
            ("Eagle Feather Trading", "Ada White", "4065550177"),
        )
        self.assertEqual((vendor["vendor_type"], vendor["spaces"], vendor["power"]), ("food", 2, True))
        self.assertEqual((vendor["goods"], vendor["booth_detail"]), ("Fry bread and tacos", "Trailer and canopy"))
        self.assertEqual((vendor["arrival_date"], vendor["booth"], vendor["notes"]), ("2026-08-14", "", ""))
        self.assertEqual(
            (vendor["created_by"], vendor["created_at"], vendor["checked_in_at"]),
            ("self", "2026-08-14T18:30:00Z", None),
        )
        self.assertNotIn("id", vendor)
        row = self.ok("GET", "/api/staff/audit", token=self.token)["audit"][0]
        self.assertEqual((row["actor"], row["action"], row["detail"]), ("self", "vendor.create", vendor["code"]))

    def test_lookup_by_code(self):
        self.ready()
        vendor = self.vendor()
        self.assertEqual(self.ok("GET", "/api/vendors/" + vendor["code"])["vendor"], vendor)
        self.err(404, "not_found", "GET", "/api/vendors/ZZZZZZ")
        self.err(404, "not_found", "GET", "/api/vendors/../etc")

    def test_registration_validation(self):
        self.ready()
        good = {
            "name": "Eagle Feather Trading",
            "contact_name": "Ada White",
            "phone": "4065550177",
            "vendor_type": "food",
            "arrival_date": "2026-08-14",
        }
        for missing in ("name", "contact_name", "phone", "vendor_type", "arrival_date"):
            self.err(400, "missing", "POST", "/api/vendors", {k: v for k, v in good.items() if k != missing}, missing)
        self.err(400, "invalid", "POST", "/api/vendors", dict(good, vendor_type="castle"))
        self.err(400, "invalid", "POST", "/api/vendors", dict(good, phone="12345"))
        self.err(400, "out_of_range", "POST", "/api/vendors", dict(good, spaces=0))
        self.err(400, "out_of_range", "POST", "/api/vendors", dict(good, spaces=11))
        self.err(400, "out_of_range", "POST", "/api/vendors", dict(good, arrival_date="2026-08-20"))
        self.err(400, "too_long", "POST", "/api/vendors", dict(good, goods="x" * 201))
        self.err(400, "too_long", "POST", "/api/vendors", dict(good, notes="x" * 301))
        self.err(400, "too_long", "POST", "/api/vendors", dict(good, booth_detail="x" * 41))
        # the day before the first session is a normal arrival day
        self.assertEqual(self.ok("POST", "/api/vendors", dict(good, arrival_date="2026-08-13"))["vendor"]["arrival_date"], "2026-08-13")

    def test_self_service_update_and_cancel(self):
        self.ready()
        vendor = self.vendor()
        path = "/api/vendors/" + vendor["code"]
        data = self.ok("PATCH", path, {"spaces": 3, "notes": "Arriving with a trailer", "booth": "A1"})
        self.assertEqual((data["vendor"]["spaces"], data["vendor"]["notes"]), (3, "Arriving with a trailer"))
        self.assertEqual(data["vendor"]["name"], "Eagle Feather Trading")  # untouched fields stay
        self.assertEqual(data["vendor"]["code"], vendor["code"])
        self.assertEqual(data["vendor"]["booth"], "")  # staff assign the booth at check-in
        self.err(400, "invalid", "PATCH", path, {"spaces": "three"})
        vendor_id = self.app.db.one("SELECT id FROM vendors WHERE code = ?", (vendor["code"],))["id"]
        self.ok("POST", "/api/staff/vendors/{}/checkin".format(vendor_id), {"booth": "A12"}, token=self.token)
        self.err(409, "bad_state", "PATCH", path, {"spaces": 3})
        self.err(409, "bad_state", "POST", path + "/cancel")
        self.assertEqual(self.ok("GET", path)["vendor"]["status"], "checked_in")
        other = self.vendor(name="Birch Bark Books")
        self.assertEqual(self.ok("POST", "/api/vendors/{}/cancel".format(other["code"])), {"ok": True})
        self.assertEqual(self.ok("GET", "/api/vendors/" + other["code"])["vendor"]["status"], "cancelled")
        actions = [r["action"] for r in self.ok("GET", "/api/staff/audit", token=self.token)["audit"]]
        for action in ("vendor.cancel", "vendor.update", "vendor.create"):
            self.assertIn(action, actions, action)

    WALKUP = {"name": "Walk-up Frames", "contact_name": "Cal Blue", "phone": "4065550166", "vendor_type": "art", "arrival_date": "2026-08-14"}

    def vendor_id(self, code):
        return self.app.db.one("SELECT id FROM vendors WHERE code = ?", (code,))["id"]

    def test_staff_list_needs_sign_in_and_filters(self):
        self.ready()
        a = self.vendor(name="Ann's Beadwork")
        b = self.vendor(name="Bob's Tacos", arrival_date="2026-08-15")
        self.err(401, "unauthorized", "GET", "/api/staff/vendors")
        self.ok("POST", "/api/staff/vendors/{}/checkin".format(self.vendor_id(b["code"])), token=self.token)
        everything = self.ok("GET", "/api/staff/vendors", token=self.token)["vendors"]
        self.assertEqual([v["code"] for v in everything], [a["code"], b["code"]])  # waiting first
        self.assertEqual([v["id"] for v in everything], [self.vendor_id(a["code"]), self.vendor_id(b["code"])])
        checked_in = self.ok("GET", "/api/staff/vendors?status=checked_in", token=self.token)["vendors"]
        self.assertEqual([v["code"] for v in checked_in], [b["code"]])
        self.assertEqual(self.ok("GET", "/api/staff/vendors?status=cancelled", token=self.token)["vendors"], [])
        self.assertEqual([v["code"] for v in self.ok("GET", "/api/staff/vendors?q=tacos", token=self.token)["vendors"]], [b["code"]])
        self.assertEqual([v["code"] for v in self.ok("GET", "/api/staff/vendors?q=" + a["code"], token=self.token)["vendors"]], [a["code"]])
        self.assertEqual(self.ok("GET", "/api/staff/vendors?q=zzz", token=self.token)["vendors"], [])
        self.err(400, "invalid", "GET", "/api/staff/vendors?status=lost", token=self.token)

    def test_staff_search_covers_what_a_vendor_sells(self):
        self.ready()
        a = self.vendor(name="Cedar Flutes", goods="Flutes and fry bread")
        self.vendor(name="Drum Makers", goods="Drums")
        found = self.ok("GET", "/api/staff/vendors?q=fry", token=self.token)["vendors"]
        self.assertEqual([v["code"] for v in found], [a["code"]])

    def test_staff_transitions(self):
        self.ready()
        vendor = self.vendor()
        base = "/api/staff/vendors/{}".format(self.vendor_id(vendor["code"]))
        self.err(401, "unauthorized", "POST", base + "/checkin", {"booth": "B-7"})
        self.err(409, "bad_state", "POST", base + "/checkout", token=self.token)
        data = self.ok("POST", base + "/checkin", {"booth": "B-7"}, token=self.token)["vendor"]
        self.assertEqual((data["status"], data["booth"], data["checked_in_at"]), ("checked_in", "B-7", "2026-08-14T18:30:00Z"))
        self.err(409, "bad_state", "POST", base + "/checkin", token=self.token)
        self.clock.set(2026, 8, 16, 21, 0)
        data = self.ok("POST", base + "/checkout", token=self.token)["vendor"]
        self.assertEqual((data["status"], data["checked_out_at"]), ("departed", "2026-08-16T21:00:00Z"))
        data = self.ok("POST", base + "/reopen", token=self.token)["vendor"]
        self.assertEqual((data["status"], data["checked_in_at"], data["checked_out_at"]), ("registered", None, None))
        self.assertEqual(self.ok("POST", base + "/checkin", token=self.token)["vendor"]["booth"], "B-7")  # remembered
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)  # an occupied booth leaves via checkout
        self.ok("POST", base + "/checkout", token=self.token)
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)  # departed is not cancelled
        self.assertEqual(self.ok("POST", base + "/reopen", token=self.token)["vendor"]["status"], "registered")
        self.assertEqual(self.ok("POST", base + "/cancel", token=self.token)["vendor"]["status"], "cancelled")
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)
        self.err(409, "bad_state", "PATCH", base, {"booth": "C1"}, token=self.token)
        self.assertEqual(self.ok("POST", base + "/reopen", token=self.token)["vendor"]["status"], "registered")
        self.err(404, "not_found", "POST", "/api/staff/vendors/999/checkin", token=self.token)
        self.err(404, "not_found", "POST", base + "/dance", token=self.token)
        self.err(400, "too_long", "POST", base + "/checkin", {"booth": "x" * 25}, token=self.token)
        self.assertEqual(self.ok("POST", base + "/checkin", {"booth": ""}, token=self.token)["vendor"]["booth"], "")  # blank is allowed
        actions = [r["action"] for r in self.ok("GET", "/api/staff/audit", token=self.token)["audit"]]
        for action in ("vendor.cancel", "vendor.reopen", "vendor.checkout", "vendor.checkin"):
            self.assertIn(action, actions, action)

    def test_staff_edit_and_walk_up_registration(self):
        self.ready()
        vendor = self.vendor()
        base = "/api/staff/vendors/{}".format(self.vendor_id(vendor["code"]))
        data = self.ok("PATCH", base, {"booth": "A1", "spaces": 9, "power": True}, token=self.token)["vendor"]
        self.assertEqual((data["booth"], data["spaces"], data["power"], data["name"]), ("A1", 9, True, "Eagle Feather Trading"))
        # The audit line names only the fields whose stored value changed.
        row = self.ok("GET", "/api/staff/audit", token=self.token)["audit"][0]
        self.assertEqual((row["action"], row["detail"]), ("vendor.update", vendor["code"] + " booth,power,spaces"))
        self.ok("PATCH", base, {"booth": "A1", "spaces": 9, "power": True}, token=self.token)  # same values again
        row = self.ok("GET", "/api/staff/audit", token=self.token)["audit"][0]
        self.assertEqual((row["action"], row["detail"]), ("vendor.update", vendor["code"] + " no change"))
        self.err(400, "invalid", "PATCH", base, {}, token=self.token)
        self.err(400, "out_of_range", "PATCH", base, {"spaces": 40}, token=self.token)
        self.err(400, "invalid", "PATCH", base, {"vendor_type": "castle"}, token=self.token)
        self.err(404, "not_found", "PATCH", "/api/staff/vendors/999", {"booth": "A1"}, token=self.token)
        self.err(401, "unauthorized", "PATCH", base, {"booth": "A2"})
        made = self.ok("POST", "/api/staff/vendors", self.WALKUP, token=self.token)["vendor"]
        self.assertRegex(made["code"], r"^[A-Z2-9]{6}$")
        self.assertEqual((made["status"], made["created_by"], made["vendor_type"]), ("registered", "staff", "art"))
        self.assertIsInstance(made["id"], int)  # the desk goes straight to the record
        found = self.ok("GET", "/api/staff/vendors/{}".format(made["id"]), token=self.token)["vendor"]
        self.assertEqual((found["code"], found["name"]), (made["code"], made["name"]))
        self.err(401, "unauthorized", "GET", "/api/staff/vendors/{}".format(made["id"]))
        self.err(404, "not_found", "GET", "/api/staff/vendors/999", token=self.token)
        self.err(401, "unauthorized", "POST", "/api/staff/vendors", self.WALKUP)
        self.err(400, "invalid", "POST", "/api/staff/vendors", dict(self.WALKUP, vendor_type="castle"), token=self.token)
        row = self.ok("GET", "/api/staff/audit", token=self.token)["audit"][0]
        self.assertEqual((row["actor"], row["action"], row["detail"]), ("staff", "vendor.create", made["code"]))

    def test_summary_counts_vendors(self):
        self.ready()
        empty = {"registered": 0, "checked_in": 0, "departed": 0, "cancelled": 0}
        self.assertEqual(self.ok("GET", "/api/staff/summary", token=self.token)["vendors"], empty)
        a, b, c, d = (self.vendor(name=n) for n in "ABCD")
        self.ok("POST", "/api/staff/vendors/{}/checkin".format(self.vendor_id(b["code"])), token=self.token)
        c_base = "/api/staff/vendors/{}".format(self.vendor_id(c["code"]))
        self.ok("POST", c_base + "/checkin", token=self.token)
        self.ok("POST", c_base + "/checkout", token=self.token)
        self.ok("POST", "/api/staff/vendors/{}/cancel".format(self.vendor_id(d["code"])), token=self.token)
        self.assertEqual(
            self.ok("GET", "/api/staff/summary", token=self.token)["vendors"],
            {"registered": 1, "checked_in": 1, "departed": 1, "cancelled": 1},
        )
        self.assertEqual(a["status"], "registered")

    def test_lookup_by_code_is_throttled_per_address(self):
        # The code alone opens a registration (phone and notes included), so
        # guessing is rate limited while a busy ground sharing one address is not.
        self.ready()
        for _ in range(300):
            self.err(404, "not_found", "GET", "/api/vendors/ZZZZZZ")
        data, resp = self.err(429, "rate_limited", "GET", "/api/vendors/ZZZZZZ")
        self.assertEqual(resp.headers["Retry-After"], str(data["error"]["retry_after"]))
        self.err(429, "rate_limited", "PATCH", "/api/vendors/ZZZZZZ", {"spaces": 2})
        self.err(404, "not_found", "GET", "/api/campsites/ZZZZZZ")  # campsites keep their own allowance
        self.err(404, "not_found", "GET", "/api/vendors/ZZZZZZ", peer="198.51.100.4")

    def test_registration_shares_the_anonymous_write_limit(self):
        self.ready()
        body = dict(self.WALKUP, contact_name="Dee Ray")
        for _ in range(60):
            self.ok("POST", "/api/vendors", body)
        self.err(429, "rate_limited", "POST", "/api/vendors", body)
        camp = {"lead_name": "John Bear", "phone": "4065550199", "party_size": 4, "unit_type": "rv", "arrival_date": "2026-08-14"}
        self.err(429, "rate_limited", "POST", "/api/campsites", camp)  # one allowance for every anonymous write
        self.assertEqual(self.app.db.one("SELECT COUNT(*) AS n FROM vendors")["n"], 60)

    def test_a_taken_code_is_skipped(self):
        self.ready()
        self.vendor()
        taken = self.app.db.one("SELECT code FROM vendors")["code"]
        with mock.patch.object(core, "random_code", side_effect=[taken, taken, "XYZ234"]):
            second = self.vendor(name="Second Vendor")
        self.assertEqual(second["code"], "XYZ234")

    def test_needs_a_set_up_event(self):
        body = {"name": "Eagle Feather Trading", "contact_name": "Ada White", "phone": "4065550177", "vendor_type": "food", "arrival_date": "2026-08-14"}
        self.err(409, "not_setup", "POST", "/api/vendors", body)
        self.err(409, "not_setup", "GET", "/api/vendors/AB234C")

    def test_existing_database_gains_the_vendors_table(self):
        # A database written before vendors existed: this schema without the
        # vendors table, already marked as schema version 1, with one camper
        # in it. Opening it must add the table and change nothing else.
        start = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS vendors")
        end = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS audit")
        path = str(pathlib.Path(self._tmp.name) / "old.sqlite3")
        conn = sqlite3.connect(path)
        conn.executescript(db.SCHEMA[:start] + db.SCHEMA[end:])
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO campsites (code, lead_name, phone, party_size, unit_type, arrival_date, created_at, updated_at)"
            " VALUES ('AB234C', 'May Little Owl', '4065550142', 4, 'tipi', '2026-08-14',"
            " '2026-08-01T12:00:00Z', '2026-08-01T12:00:00Z')"
        )
        conn.commit()
        conn.close()
        database = db.Database(path)
        tables = [r[0] for r in database.all("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        self.assertIn("vendors", tables)
        self.assertEqual(database.one("PRAGMA user_version")[0], 1)
        camper = database.one("SELECT lead_name, party_size, status FROM campsites WHERE code = 'AB234C'")
        self.assertEqual(tuple(camper), ("May Little Owl", 4, "registered"))  # the old rows are untouched
        columns = [r["name"] for r in database.all("PRAGMA table_info(vendors)")]
        self.assertEqual(columns[:3] + columns[-2:], ["id", "code", "name", "checked_in_at", "checked_out_at"])
        with database.write() as c:
            c.execute(
                "INSERT INTO vendors (code, name, contact_name, phone, vendor_type, arrival_date, created_at, updated_at)"
                " VALUES ('CD567E', 'Eagle Feather Trading', 'Ada White', '4065550177', 'food', '2026-08-14',"
                " '2026-08-01T12:00:00Z', '2026-08-01T12:00:00Z')"
            )
        vendor = database.one("SELECT status, spaces, power FROM vendors WHERE code = 'CD567E'")
        self.assertEqual(tuple(vendor), ("registered", 1, 0))  # the new table takes a row, defaults and all
        database.close()


class TestDrumGroups(Base):
    """A drum group is one registration: a code and QR pass like a vendor, a
    check-in for the group as a whole, and points per Grand Entry like a dancer."""

    GOOD = {
        "name": "Eagle Creek Singers",
        "contact_name": "Ada White",
        "phone": "4065550177",
        "group_size": 12,
        "drums": 2,
    }

    def drum_id(self, code):
        return self.app.db.one("SELECT id FROM drum_groups WHERE code = ?", (code,))["id"]

    def test_registration_returns_a_code_and_a_pass(self):
        self.ready()
        group = self.drum_group(notes="Two hand drums and a big drum")
        self.assertRegex(group["code"], r"^[A-Z2-9]{6}$")
        self.assertEqual(group["status"], "registered")
        self.assertEqual(
            (group["name"], group["contact_name"], group["phone"], group["group_size"], group["drums"]),
            ("Eagle Creek Singers", "Ada White", "4065550177", 12, 2),
        )
        self.assertEqual((group["notes"], group["drum"], group["points"]), ("Two hand drums and a big drum", "", 0))
        self.assertEqual((group["created_by"], group["created_at"], group["checked_in_at"]), ("self", "2026-08-14T18:30:00Z", None))
        self.assertNotIn("id", group)  # the public pass carries no database id
        # The group's QR is a drum group pass the server reads back.
        self.assertEqual(core.parse_qr(core.qr_payload("drum_group", group["code"])), {"kind": "drum_group", "code": group["code"]})
        row = self.ok("GET", "/api/staff/audit", token=self.token)["audit"][0]
        self.assertEqual((row["actor"], row["action"], row["detail"]), ("self", "drum_group.create", group["code"]))

    def test_registration_validation(self):
        self.ready()
        for missing in ("name", "contact_name", "phone"):
            self.err(400, "missing", "POST", "/api/drum-groups", {k: v for k, v in self.GOOD.items() if k != missing}, missing)
        self.err(400, "invalid", "POST", "/api/drum-groups", dict(self.GOOD, phone="12345"))
        self.err(400, "out_of_range", "POST", "/api/drum-groups", dict(self.GOOD, group_size=0))
        self.err(400, "out_of_range", "POST", "/api/drum-groups", dict(self.GOOD, group_size=41))
        self.err(400, "out_of_range", "POST", "/api/drum-groups", dict(self.GOOD, drums=0))
        self.err(400, "out_of_range", "POST", "/api/drum-groups", dict(self.GOOD, drums=11))
        self.err(400, "invalid", "POST", "/api/drum-groups", dict(self.GOOD, group_size="twelve"))
        self.err(400, "too_long", "POST", "/api/drum-groups", dict(self.GOOD, name="x" * 61))
        self.err(400, "too_long", "POST", "/api/drum-groups", dict(self.GOOD, notes="x" * 301))
        # The defaults are what a group with no counts still gets.
        group = self.ok("POST", "/api/drum-groups", {"name": "Bare Minimum", "contact_name": "Dee Ray", "phone": "4065550111"})["drum_group"]
        self.assertEqual((group["group_size"], group["drums"]), (1, 1))

    def test_lookup_by_code_and_its_own_throttle(self):
        self.ready()
        group = self.drum_group()
        for _ in range(300):
            self.err(404, "not_found", "GET", "/api/drum-groups/ZZZZZZ")
        data, resp = self.err(429, "rate_limited", "GET", "/api/drum-groups/ZZZZZZ")
        self.assertEqual(resp.headers["Retry-After"], str(data["error"]["retry_after"]))
        # Vendors keep their own allowance, and another address is unaffected.
        self.err(404, "not_found", "GET", "/api/vendors/ZZZZZZ")
        other = "198.51.100.4"
        self.assertEqual(self.ok("GET", "/api/drum-groups/" + group["code"], peer=other)["drum_group"], group)
        self.err(404, "not_found", "GET", "/api/drum-groups/../etc", peer=other)
        self.err(404, "not_found", "GET", "/api/drum-groups/ZZZZZZ", peer=other)

    def test_self_service_update_and_cancel(self):
        self.ready()
        group = self.drum_group()
        path = "/api/drum-groups/" + group["code"]
        data = self.ok("PATCH", path, {"group_size": 9, "drums": 3, "notes": "Arriving Saturday"})
        self.assertEqual((data["drum_group"]["group_size"], data["drum_group"]["drums"]), (9, 3))
        self.assertEqual(data["drum_group"]["notes"], "Arriving Saturday")
        self.assertEqual(data["drum_group"]["name"], "Eagle Creek Singers")  # untouched fields stay
        self.assertEqual(data["drum_group"]["code"], group["code"])
        self.err(400, "invalid", "PATCH", path, {"group_size": "nine"})
        self.ok("POST", "/api/staff/drum-groups/{}/checkin".format(self.drum_id(group["code"])), {"session_id": 1}, token=self.token)
        self.err(409, "bad_state", "PATCH", path, {"group_size": 9})
        self.err(409, "bad_state", "POST", path + "/cancel")
        other = self.drum_group(name="Birch Bark Singers")
        self.assertEqual(self.ok("POST", "/api/drum-groups/{}/cancel".format(other["code"])), {"ok": True})
        self.assertEqual(self.ok("GET", "/api/drum-groups/" + other["code"])["drum_group"]["status"], "cancelled")
        self.err(409, "bad_state", "POST", "/api/drum-groups/{}/cancel".format(other["code"]))
        actions = [r["action"] for r in self.ok("GET", "/api/staff/audit", token=self.token)["audit"]]
        for action in ("drum_group.cancel", "drum_group.update", "drum_group.create"):
            self.assertIn(action, actions, action)

    def test_staff_list_needs_sign_in_and_filters(self):
        self.ready()
        a = self.drum_group(name="Ann Singers")
        b = self.drum_group(name="Bob Singers")
        self.err(401, "unauthorized", "GET", "/api/staff/drum-groups")
        self.ok("POST", "/api/staff/drum-groups/{}/checkin".format(self.drum_id(b["code"])), {"session_id": 1}, token=self.token)
        everything = self.ok("GET", "/api/staff/drum-groups", token=self.token)["drum_groups"]
        self.assertEqual([g["code"] for g in everything], [a["code"], b["code"]])  # waiting first
        self.assertEqual([g["points"] for g in everything], [0, 5])
        self.assertEqual([g["checkins"] for g in everything], [0, 1])
        self.assertEqual([g["id"] for g in everything], [self.drum_id(a["code"]), self.drum_id(b["code"])])
        checked_in = self.ok("GET", "/api/staff/drum-groups?status=checked_in", token=self.token)["drum_groups"]
        self.assertEqual([g["code"] for g in checked_in], [b["code"]])
        self.assertEqual(self.ok("GET", "/api/staff/drum-groups?status=cancelled", token=self.token)["drum_groups"], [])
        self.assertEqual([g["code"] for g in self.ok("GET", "/api/staff/drum-groups?q=bob", token=self.token)["drum_groups"]], [b["code"]])
        self.assertEqual([g["code"] for g in self.ok("GET", "/api/staff/drum-groups?q=" + a["code"], token=self.token)["drum_groups"]], [a["code"]])
        self.assertEqual(self.ok("GET", "/api/staff/drum-groups?q=zzz", token=self.token)["drum_groups"], [])
        self.err(400, "invalid", "GET", "/api/staff/drum-groups?status=lost", token=self.token)
        self.err(401, "unauthorized", "GET", "/api/staff/drum-groups/1")

    def test_staff_walk_up_registration_and_edit(self):
        self.ready()
        made = self.ok("POST", "/api/staff/drum-groups", dict(self.GOOD, name="Walk-up Singers"), token=self.token)["drum_group"]
        self.assertRegex(made["code"], r"^[A-Z2-9]{6}$")
        self.assertEqual((made["status"], made["created_by"]), ("registered", "staff"))
        self.assertIsInstance(made["id"], int)  # the desk goes straight to the record
        base = "/api/staff/drum-groups/{}".format(made["id"])
        found = self.ok("GET", base, token=self.token)["drum_group"]
        self.assertEqual((found["code"], found["name"]), (made["code"], made["name"]))
        self.assertEqual(found["checkins"], [])
        data = self.ok("PATCH", base, {"drum": "Arbor 2", "group_size": 8}, token=self.token)["drum_group"]
        self.assertEqual((data["drum"], data["group_size"]), ("Arbor 2", 8))
        row = self.ok("GET", "/api/staff/audit", token=self.token)["audit"][0]
        self.assertEqual((row["action"], row["detail"]), ("drum_group.update", made["code"] + " drum,group_size"))
        self.err(400, "invalid", "PATCH", base, {}, token=self.token)
        self.err(404, "not_found", "PATCH", "/api/staff/drum-groups/999", {"drum": "A1"}, token=self.token)
        self.err(401, "unauthorized", "PATCH", base, {"drum": "A2"})
        self.err(401, "unauthorized", "POST", "/api/staff/drum-groups", self.GOOD)

    def test_staff_transitions_and_checkin_points(self):
        self.ready()
        group = self.drum_group()
        base = "/api/staff/drum-groups/{}".format(self.drum_id(group["code"]))
        self.err(409, "bad_state", "POST", base + "/checkout", token=self.token)
        data = self.ok("POST", base + "/checkin", {"session_id": 1, "drum": "Arbor 2"}, token=self.token)
        self.assertEqual(data["points_awarded"], 5)
        self.assertEqual(
            (data["drum_group"]["status"], data["drum_group"]["drum"], data["drum_group"]["checked_in_at"]),
            ("checked_in", "Arbor 2", "2026-08-14T18:30:00Z"),
        )
        self.assertEqual(data["checkin"]["session"]["label"], "Afternoon Session")
        self.assertEqual(data["drum_group"]["checkins"][0]["session_id"], 1)
        self.err(409, "already_checked_in", "POST", base + "/checkin", {"session_id": 1}, token=self.token)
        # Another Grand Entry is a separate check-in and separate points.
        second = self.ok("POST", base + "/checkin", {"session_id": 2}, token=self.token)
        self.assertEqual((second["points_awarded"], second["drum_group"]["points"]), (5, 10))
        ledger = self.ok("GET", "/api/staff/points?subject_type=drum_group&subject_id={}".format(self.drum_id(group["code"])), token=self.token)["entries"]
        self.assertEqual([(e["reason"], e["points"], e["session"]["label"]) for e in ledger], [("checkin", 5, "Evening Session"), ("checkin", 5, "Afternoon Session")])
        self.err(404, "not_found", "POST", base + "/checkin", {"session_id": 999}, token=self.token)
        self.err(404, "not_found", "POST", "/api/staff/drum-groups/999/checkin", {"session_id": 1}, token=self.token)
        self.err(401, "unauthorized", "POST", base + "/checkin", {"session_id": 1})
        data = self.ok("POST", base + "/checkout", token=self.token)["drum_group"]
        self.assertEqual((data["status"], data["checked_out_at"]), ("departed", "2026-08-14T18:30:00Z"))
        self.err(409, "bad_state", "POST", base + "/cancel", token=self.token)  # departed is not cancelled
        data = self.ok("POST", base + "/reopen", token=self.token)["drum_group"]
        self.assertEqual((data["status"], data["checked_in_at"], data["checked_out_at"]), ("registered", None, None))
        self.assertEqual(self.ok("POST", base + "/cancel", token=self.token)["drum_group"]["status"], "cancelled")
        self.err(409, "bad_state", "POST", base + "/checkin", {"session_id": 3}, token=self.token)
        self.err(404, "not_found", "POST", "/api/staff/drum-groups/999/checkout", token=self.token)
        actions = [r["action"] for r in self.ok("GET", "/api/staff/audit", token=self.token)["audit"]]
        for action in ("drum_group.cancel", "drum_group.reopen", "drum_group.checkout", "drum_group.checkin"):
            self.assertIn(action, actions, action)

    def test_checkin_is_an_arrival_not_a_grand_entry_window(self):
        # A group arrives for the day: the Grand Entry window does not close the desk.
        self.ready()
        group = self.drum_group()
        self.clock.set(2026, 8, 14, 9, 0)  # hours before the first Grand Entry
        data = self.ok("POST", "/api/staff/drum-groups/{}/checkin".format(self.drum_id(group["code"])), {"session_id": 1}, token=self.token)
        self.assertEqual((data["drum_group"]["status"], data["points_awarded"]), ("checked_in", 5))

    def test_undo_reverses_points_and_returns_the_group_to_waiting(self):
        self.ready()
        group = self.drum_group()
        gid = self.drum_id(group["code"])
        base = "/api/staff/drum-groups/{}".format(gid)
        self.ok("POST", base + "/checkin", {"session_id": 1}, token=self.token)
        self.ok("POST", base + "/checkin", {"session_id": 2}, token=self.token)
        self.assertEqual(self.ok("DELETE", base + "/checkins/2", token=self.token), {"ok": True, "points_reversed": -5})
        detail = self.ok("GET", base, token=self.token)
        self.assertEqual((detail["drum_group"]["points"], detail["drum_group"]["status"]), (5, "checked_in"))
        self.assertEqual([c["session_id"] for c in detail["drum_group"]["checkins"]], [1])
        self.ok("DELETE", base + "/checkins/1", token=self.token)
        detail = self.ok("GET", base, token=self.token)
        self.assertEqual((detail["drum_group"]["points"], detail["drum_group"]["status"]), (0, "registered"))
        self.assertEqual(detail["drum_group"]["checkins"], [])
        self.assertIsNone(detail["drum_group"]["checked_in_at"])
        self.assertEqual([e["points"] for e in detail["points"]], [-5, -5, 5, 5])  # append-only, reversals on top
        self.err(404, "not_found", "DELETE", base + "/checkins/1", token=self.token)

    def test_drum_group_earns_place_and_manual_points(self):
        self.ready()
        group = self.drum_group()
        gid = self.drum_id(group["code"])
        self.ok("POST", "/api/staff/points", {"subject_type": "drum_group", "subject_id": gid, "place": 1, "session_id": 1}, token=self.token)
        entry = self.ok(
            "POST", "/api/staff/points",
            {"subject_type": "drum_group", "subject_id": gid, "reason": "manual", "points": -2, "note": "judge correction"},
            token=self.token,
        )["entry"]
        self.assertEqual(entry["points"], -2)
        self.assertEqual(self.ok("GET", "/api/drum-groups/" + group["code"])["drum_group"]["points"], 3)
        self.err(400, "invalid", "POST", "/api/staff/points", {"subject_type": "drum_group", "subject_id": gid, "reason": "checkin", "points": 5}, token=self.token)
        self.err(404, "not_found", "POST", "/api/staff/points", {"subject_type": "drum_group", "subject_id": 999, "reason": "manual", "points": 1}, token=self.token)
        self.ok("POST", "/api/drum-groups/{}/cancel".format(group["code"]))
        self.err(409, "bad_state", "POST", "/api/staff/points", {"subject_type": "drum_group", "subject_id": gid, "reason": "manual", "points": 1}, token=self.token)

    def test_summary_counts_drum_groups(self):
        self.ready()
        empty = {"registered": 0, "checked_in": 0, "departed": 0, "cancelled": 0}
        self.assertEqual(self.ok("GET", "/api/staff/summary", token=self.token)["drum_groups"], empty)
        a, b, c, d = (self.drum_group(name=n) for n in "ABCD")
        self.ok("POST", "/api/staff/drum-groups/{}/checkin".format(self.drum_id(b["code"])), {"session_id": 1}, token=self.token)
        c_base = "/api/staff/drum-groups/{}".format(self.drum_id(c["code"]))
        self.ok("POST", c_base + "/checkin", {"session_id": 1}, token=self.token)
        self.ok("POST", c_base + "/checkout", token=self.token)
        self.ok("POST", "/api/drum-groups/{}/cancel".format(d["code"]))
        self.assertEqual(
            self.ok("GET", "/api/staff/summary", token=self.token)["drum_groups"],
            {"registered": 1, "checked_in": 1, "departed": 1, "cancelled": 1},
        )
        self.assertEqual(a["status"], "registered")

    def test_a_zero_point_checkin_still_protects_its_session(self):
        # The session cannot be deleted out from under a check-in row; it is archived.
        self.ready()
        self.ok("PATCH", "/api/staff/event", {"rules": dict(core.DEFAULT_RULES, checkin=0)}, token=self.token)
        group = self.drum_group()
        data = self.ok("POST", "/api/staff/drum-groups/{}/checkin".format(self.drum_id(group["code"])), {"session_id": 6}, token=self.token)
        self.assertEqual(data["points_awarded"], 0)
        self.assertEqual(self.ok("DELETE", "/api/staff/sessions/6", token=self.token), {"archived": True})

    def test_a_taken_code_is_skipped(self):
        self.ready()
        self.drum_group()
        taken = self.app.db.one("SELECT code FROM drum_groups")["code"]
        with mock.patch.object(core, "random_code", side_effect=[taken, taken, "XYZ234"]):
            second = self.drum_group(name="Second Singers")
        self.assertEqual(second["code"], "XYZ234")

    def test_registration_shares_the_anonymous_write_limit(self):
        self.ready()
        body = dict(self.GOOD, contact_name="Dee Ray")
        for _ in range(60):
            self.ok("POST", "/api/drum-groups", body)
        self.err(429, "rate_limited", "POST", "/api/drum-groups", body)
        self.assertEqual(self.app.db.one("SELECT COUNT(*) AS n FROM drum_groups")["n"], 60)

    def test_needs_a_set_up_event(self):
        self.err(409, "not_setup", "POST", "/api/drum-groups", self.GOOD)
        self.err(409, "not_setup", "GET", "/api/drum-groups/AB234C")

    def test_existing_database_gains_drum_groups_and_a_wider_ledger(self):
        # A database written before drum groups existed: the schema without the
        # two tables, the old ledger rule, one dancer checked in. Opening it
        # must add the tables, widen the ledger and change no row.
        start = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS drum_groups")
        end = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS audit")
        old = (db.SCHEMA[:start] + db.SCHEMA[end:]).replace("'dancer', 'royalty', 'drum_group'", "'dancer', 'royalty'")
        path = str(pathlib.Path(self._tmp.name) / "old-drums.sqlite3")
        conn = sqlite3.connect(path)
        conn.executescript(old)
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO sessions (label, date, grand_entry, notes, created_at) VALUES ('Afternoon', '2026-08-14', '13:00', '', '2026-08-01T12:00:00Z')")
        conn.execute("INSERT INTO categories (division, age_group, style, name) VALUES ('Mens', 'Adult', 'Grass', 'Adult Mens Grass')")
        conn.execute("INSERT INTO dancers (number, first_name, last_name, category_id, token, created_at, updated_at) VALUES (1, 'May', 'Little Owl', 1, 'tok', '2026-08-01T12:00:00Z', '2026-08-01T12:00:00Z')")
        conn.execute("INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, created_at) VALUES ('dancer', 1, 1, 5, 'checkin', 'Checked in', '2026-08-01T12:00:00Z')")
        conn.execute("INSERT INTO checkins (dancer_id, session_id, checked_at, ledger_id) VALUES (1, 1, '2026-08-01T12:00:00Z', 1)")
        conn.commit()
        conn.close()
        database = db.Database(path)
        tables = [r[0] for r in database.all("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        self.assertIn("drum_groups", tables)
        self.assertIn("drum_checkins", tables)
        self.assertEqual(database.one("PRAGMA user_version")[0], 1)
        self.assertEqual(tuple(database.one("SELECT id, subject_type, points, note FROM ledger")), (1, "dancer", 5, "Checked in"))
        self.assertEqual(database.one("SELECT ledger_id FROM checkins")[0], 1)  # the old link still holds
        self.assertEqual(database.all("PRAGMA foreign_key_check"), [])
        columns = [r["name"] for r in database.all("PRAGMA table_info(drum_groups)")]
        self.assertEqual(columns[:6], ["id", "code", "name", "contact_name", "phone", "group_size"])
        self.assertEqual(columns[-2:], ["checked_in_at", "checked_out_at"])
        with database.write() as c:
            c.execute(
                "INSERT INTO drum_groups (code, name, contact_name, phone, created_at, updated_at)"
                " VALUES ('CD567E', 'Eagle Creek Singers', 'Ada White', '4065550177',"
                " '2026-08-01T12:00:00Z', '2026-08-01T12:00:00Z')"
            )
            c.execute(
                "INSERT INTO ledger (subject_type, subject_id, session_id, points, reason, note, created_at, created_by)"
                " VALUES ('drum_group', 1, 1, 5, 'checkin', 'Checked in', '2026-08-01T12:00:00Z', 'staff')"
            )
        self.assertEqual(tuple(database.one("SELECT status, group_size, drums, drum FROM drum_groups")), ("registered", 1, 1, ""))
        self.assertEqual(database.one("SELECT COUNT(*) AS n FROM ledger")["n"], 2)
        # The widened rule is still a rule: an unknown subject is refused.
        with self.assertRaises(sqlite3.IntegrityError):
            with database.write() as c:
                c.execute(
                    "INSERT INTO ledger (subject_type, subject_id, points, reason, created_at)"
                    " VALUES ('vendor', 1, 1, 'manual', '2026-08-01T12:00:00Z')"
                )
        database.close()


class TestStaffAdmin(Base):
    def test_sessions_crud(self):
        self.ready()
        made = self.ok("POST", "/api/staff/sessions", {"label": "Drum Contest", "date": "2026-08-15", "grand_entry": "10:00", "notes": ""}, token=self.token)["session"]
        self.assertEqual(made["id"], 7)
        self.err(400, "invalid", "POST", "/api/staff/sessions", {"label": "X", "date": "2026-08-15", "grand_entry": "7am"}, token=self.token)
        self.err(400, "missing", "POST", "/api/staff/sessions", {"label": "X"}, token=self.token)
        patched = self.ok("PATCH", "/api/staff/sessions/7", {"grand_entry": "10:30"}, token=self.token)["session"]
        self.assertEqual((patched["grand_entry"], patched["label"]), ("10:30", "Drum Contest"))
        self.assertEqual(self.ok("DELETE", "/api/staff/sessions/7", token=self.token), {"deleted": True})
        self.err(404, "not_found", "DELETE", "/api/staff/sessions/7", token=self.token)
        dancer = self.register()
        self.checkin(dancer["id"], session_id=6, force=True)
        self.assertEqual(self.ok("DELETE", "/api/staff/sessions/6", token=self.token), {"archived": True})
        self.assertEqual(len(self.ok("GET", "/api/bootstrap")["sessions"]), 5)
        self.err(404, "not_found", "POST", "/api/staff/checkins", {"dancer_id": dancer["id"], "session_id": 6, "force": True}, token=self.token)
        self.ok("PATCH", "/api/staff/sessions/6", {"archived": False}, token=self.token)
        self.assertEqual(len(self.ok("GET", "/api/bootstrap")["sessions"]), 6)

    def test_categories_crud(self):
        self.ready()
        made = self.ok("POST", "/api/staff/categories", {"division": "Women's", "age_group": "Adult (18-54)", "style": "Buckskin", "name": "Adult Women's Buckskin"}, token=self.token)["category"]
        self.assertEqual(made["id"], 46)  # 45 starter categories are seeded first
        self.err(400, "invalid", "POST", "/api/staff/categories", {"division": "W", "age_group": "A", "style": "S", "name": "x"}, token=self.token)
        self.err(400, "missing", "POST", "/api/staff/categories", {"division": "Women's", "age_group": "Adult (18-54)", "style": "Buckskin"}, token=self.token)
        self.ok("PATCH", "/api/staff/categories/46", {"name": "Adult Women's Buckskin Dress"}, token=self.token)
        self.assertEqual(self.ok("DELETE", "/api/staff/categories/46", token=self.token), {"deleted": True})
        self.register()
        self.assertEqual(self.ok("DELETE", "/api/staff/categories/1", token=self.token), {"archived": True})
        self.err(400, "invalid", "POST", "/api/dancers", {"first_name": "A", "last_name": "B", "category_id": 1})
        self.err(400, "invalid", "PATCH", "/api/staff/dancers/1", {"category_id": 1}, token=self.token)
        self.ok("PATCH", "/api/staff/categories/1", {"archived": False}, token=self.token)
        self.ok("PATCH", "/api/staff/dancers/1", {"category_id": 1}, token=self.token)
        self.err(404, "not_found", "DELETE", "/api/staff/categories/999", token=self.token)

    def test_event_update_rules_and_pin(self):
        self.ready()
        event = self.ok("GET", "/api/staff/event", token=self.token)
        self.assertEqual(event["event"]["rules"], core.DEFAULT_RULES)
        self.assertEqual(len(event["sessions"]), 6)
        self.assertEqual(len(event["categories"]), 45)
        data = self.ok("PATCH", "/api/staff/event", {"name": "Renamed", "rules": dict(core.DEFAULT_RULES, checkin=10, checkin_opens_min=90)}, token=self.token)
        self.assertEqual(data["event"]["name"], "Renamed")
        self.assertEqual(data["event"]["rules"]["checkin"], 10)
        self.err(400, "invalid", "PATCH", "/api/staff/event", {"rules": {"places": {}}}, token=self.token)
        self.err(400, "invalid", "PATCH", "/api/staff/event", {}, token=self.token)
        self.err(400, "invalid", "PATCH", "/api/staff/event", {"end_date": "2026-08-01"}, token=self.token)
        # A second staff device is signed in before the PIN changes.
        other = self.login(pin=PIN, peer="198.51.100.8")
        self.ok("GET", "/api/staff/summary", token=other)
        self.assertEqual(self.ok("POST", "/api/staff/event/pin", {"pin": "9999"}, token=self.token), {"ok": True})
        self.err(401, "bad_pin", "POST", "/api/staff/session", {"pin": PIN}, peer="198.51.100.9")
        # The old PIN no longer works and the other device's token is revoked;
        # the device that changed the PIN keeps working.
        self.err(401, "unauthorized", "GET", "/api/staff/summary", token=other)
        self.ok("GET", "/api/staff/summary", token=self.token)
        self.login(pin="9999", peer="198.51.100.9")
        self.assertEqual(self.ok("GET", "/api/bootstrap")["event"]["name"], "Renamed")

    def test_audit_log(self):
        self.ready()
        dancer = self.register()
        self.checkin(dancer["id"])
        log = self.ok("GET", "/api/staff/audit", token=self.token)["audit"]
        actions = [row["action"] for row in log]
        self.assertEqual(actions[:3], ["checkin", "dancer.create", "event.create"])
        self.assertEqual(log[0]["actor"], "staff")
        self.assertEqual(log[1]["actor"], "self")
        self.assertEqual(len(self.ok("GET", "/api/staff/audit?limit=2", token=self.token)["audit"]), 2)
        self.err(400, "invalid", "GET", "/api/staff/audit?limit=x", token=self.token)


class TestHardening(Base):
    def test_static_and_spa_fallback(self):
        status, _, resp = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(resp.content_type.startswith("text/html"))
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'self'", resp.headers["Content-Security-Policy"])
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertEqual(resp.headers["Cache-Control"], "no-cache")
        self.assertRegex(resp.headers["ETag"], r'^"[0-9a-f]{20}"$')
        status, _, resp = self.call("GET", "/schedule")
        self.assertEqual(status, 200)
        self.assertTrue(resp.content_type.startswith("text/html"))
        self.assertEqual(self.call("GET", "/nope.css")[0], 404)
        etag = resp.headers["ETag"]
        status, _, resp = self.call("GET", "/", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(resp.data, b"")

    def test_static_traversal_is_blocked(self):
        for path in ("/../etc/passwd", "/%2e%2e/%2e%2e/%2e%2e/etc/passwd", "/..%2f..%2fetc%2fpasswd", "/api/../../etc/passwd"):
            status, data, resp = self.call("GET", path)
            self.assertIn(status, (403, 404), path)
            self.assertNotIn(b"root:", resp.data)

    def test_forwarded_for_trusted_only_from_loopback(self):
        self.ready()
        for _ in range(60):
            self.app.rate.hit("post:198.51.100.60", 60, 60)
        body = {"first_name": "A", "last_name": "B", "category_id": 1}
        # proxy on loopback: the forwarded address is the client
        self.err(429, "rate_limited", "POST", "/api/dancers", body, peer="127.0.0.1", headers={"X-Forwarded-For": "203.0.113.1, 198.51.100.60"})
        # a remote peer forging the header is ignored
        self.assertEqual(self.call("POST", "/api/dancers", body, peer="10.9.8.7", headers={"X-Forwarded-For": "198.51.100.60"})[0], 201)

    def test_client_address_normalisation(self):
        from powwow.api import client_ip, normalize_ip

        self.assertEqual(normalize_ip("2001:db8:abcd:1234:5678:9abc:def0:1234"), "2001:db8:abcd:1234::")
        self.assertEqual(normalize_ip(" 203.0.113.5 "), "203.0.113.5")
        self.assertEqual(normalize_ip("garbage"), "garbage")
        self.assertEqual(client_ip({"X-Forwarded-For": "bad"}, "127.0.0.1"), "bad")
        self.assertEqual(client_ip({"X-Forwarded-For": ""}, "127.0.0.1"), "127.0.0.1")
        self.assertEqual(client_ip({}, "garbage"), "garbage")
        self.assertEqual(client_ip({}, "::1"), "::1")

    def test_error_responses_carry_security_headers(self):
        status, data, resp = self.call("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(self.call("GET", "/api/nope")[0], 404)

    def test_internal_errors_are_not_leaked(self):
        self.ready()
        with mock.patch.object(self.app, "get_event", side_effect=RuntimeError("secret db path /var/lib/x")):
            status, data, resp = self.call("GET", "/api/health")
        self.assertEqual(status, 500)
        self.assertEqual(data, {"error": {"code": "internal", "message": "Something went wrong on our side."}})


class TestHTTPServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.app, cls.clock = make_app(cls._tmp.name)
        with mock.patch.object(core, "PIN_ITERATIONS", 1000):
            status, data, _ = call(cls.app, "POST", "/api/setup", {
                "setup_key": SETUP_KEY, "name": "Socket Test", "start_date": "2026-08-14", "end_date": "2026-08-14", "tz": "UTC", "pin": PIN,
            }, peer="127.0.0.1")
        assert status == 201, data
        cls.server = serve(cls.app, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls._tmp.cleanup()

    def connection(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def test_keep_alive_end_to_end(self):
        conn = self.connection()
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(resp.read())["setup_required"], False)
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        body = json.dumps({"first_name": "Ana", "last_name": "Blue Bird", "category_id": 3}).encode()
        conn.request("POST", "/api/dancers", body, {"Content-Type": "application/json", "Content-Length": str(len(body))})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 201)
        self.assertEqual(json.loads(resp.read())["dancer"]["number"], 1)
        conn.request("GET", "/api/nope")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 404)
        self.assertEqual(json.loads(resp.read())["error"]["code"], "not_found")
        conn.close()

    def test_head_has_headers_but_no_body(self):
        conn = self.connection()
        conn.request("HEAD", "/api/health")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.read(), b"")
        conn.close()

    def _response(self, sock):
        """Read one whole response (head and body) from a raw socket."""
        head = b""
        while b"\r\n\r\n" not in head:
            part = sock.recv(4096)
            self.assertTrue(part, "connection closed before the head ended")
            head += part
        head, _, rest = head.partition(b"\r\n\r\n")
        size = int(re.search(br"Content-Length: (\d+)", head).group(1))
        while len(rest) < size:
            part = sock.recv(4096)
            self.assertTrue(part, "connection closed before the body ended")
            rest += part
        return head + b"\r\n\r\n" + rest

    def _oversized(self, declared):
        """Open a connection and send the head of an oversized POST plus its first 100 bytes."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(sock.close)
        sock.sendall(
            b"POST /api/dancers HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % declared
            + b"x" * 100
        )
        return sock

    def test_oversized_body_is_refused(self):
        declared = MAX_BODY_BYTES + 1
        sock = self._oversized(declared)
        sock.sendall(b"x" * (declared - 100))
        head = self._response(sock)
        self.assertTrue(head.startswith(b"HTTP/1.1 413"), head[:80])
        self.assertIn(b"too_large", head)

    def test_oversized_body_is_answered_only_after_it_arrives(self):
        """A proxy that is still uploading gets the 413 after its last byte, never
        mid-upload: an early answer races its write."""
        declared = MAX_BODY_BYTES + 4600
        sock = self._oversized(declared)
        sock.settimeout(0.4)
        with self.assertRaises(socket.timeout):
            sock.recv(4096)  # nothing yet: the server is waiting for the rest
        sock.settimeout(10)
        sock.sendall(b"x" * (declared - 100))
        head = self._response(sock)
        self.assertTrue(head.startswith(b"HTTP/1.1 413"), head[:80])
        self.assertEqual(sock.recv(1024), b"")  # closed after the answer

    def test_oversized_body_whose_rest_never_comes_is_still_refused(self):
        """The wait is bounded: a sender that stops mid-upload is answered within the drain bound."""
        declared = MAX_BODY_BYTES + 4600
        sock = self._oversized(declared)
        started = time.monotonic()
        try:
            head = self._response(sock)
        except TimeoutError:  # the socket's own 10 s, well past the bound asserted below
            self.fail("no answer within %s seconds: the wait for the rest is not bounded" % sock.gettimeout())
        waited = time.monotonic() - started
        self.assertTrue(head.startswith(b"HTTP/1.1 413"), head[:80])
        self.assertGreaterEqual(waited, DRAIN_SECONDS * 0.5)
        self.assertLess(waited, DRAIN_SECONDS + 5)

    def test_refused_body_is_logged(self):
        """The refusal leaves a line in the journal, as every answered request does."""
        declared = MAX_BODY_BYTES + 4600
        sink = io.StringIO()
        with contextlib.redirect_stderr(sink):
            sock = self._oversized(declared)
            try:
                sock.sendall(b"x" * (declared - 100))
            except ConnectionError:
                pass  # a server that answers without reading may already have closed
            self._response(sock)
            line = None
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                line = next((l for l in sink.getvalue().splitlines() if "-> 413" in l), None)
                if line:
                    break
                time.sleep(0.02)
        self.assertIsNotNone(line)
        self.assertRegex(
            line,
            r"^\d\d:\d\d:\d\d POST /api/dancers -> 413 \(refused: declared %d bytes, limit %d\)$" % (declared, MAX_BODY_BYTES),
        )

    def test_invalid_content_length_closes_the_connection(self):
        """Nothing was read, so the bytes that follow must not be taken as a next request."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(sock.close)
        sock.sendall(
            b"POST /api/dancers HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: abc\r\n\r\n"
            b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n"
        )
        head = self._response(sock)
        self.assertTrue(head.startswith(b"HTTP/1.1 400"), head[:80])
        self.assertEqual(sock.recv(1024), b"")  # closed: no second answer

    def test_chunked_body_is_refused(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(b"POST /api/dancers HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
        head = sock.recv(4096).decode()
        sock.close()
        self.assertTrue(head.startswith("HTTP/1.1 411"), head[:80])

    def test_static_over_socket(self):
        conn = self.connection()
        conn.request("GET", "/")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn("text/html", resp.getheader("Content-Type"))
        self.assertIn("frame-ancestors 'none'", resp.getheader("Content-Security-Policy"))
        self.assertTrue(resp.read().strip().endswith(b"</html>"))
        conn.close()

    def test_client_reset_mid_request_is_logged_quietly(self):
        """A peer that resets while we are still reading its request line is
        routine (flaky phones), not a fault: one log line, no traceback."""
        buffer = io.StringIO()
        with mock.patch.object(sys, "stderr", buffer):
            for _ in range(3):
                sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                sock.sendall(b"GET /api/health HTTP/1.")  # no line end: the server keeps reading
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                sock.close()  # RST, not FIN
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and buffer.getvalue().count("went away mid-request") < 3:
                time.sleep(0.02)
        text = buffer.getvalue()
        self.assertEqual(text.count("went away mid-request"), 3, text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("Exception occurred", text)
        conn = self.connection()  # the server is unharmed
        conn.request("GET", "/api/health")
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()

    def test_unexpected_handler_fault_keeps_full_traceback(self):
        server = serve(self.app, "127.0.0.1", 0)
        server.server_close()  # never started; handle_error is exercised directly
        buffer = io.StringIO()
        with mock.patch.object(sys, "stderr", buffer):
            try:
                raise ValueError("boom")
            except ValueError:
                server.handle_error(None, ("127.0.0.1", 4321))
        text = buffer.getvalue()
        self.assertIn("Traceback (most recent call last)", text)
        self.assertIn("ValueError: boom", text)


if __name__ == "__main__":
    unittest.main()
