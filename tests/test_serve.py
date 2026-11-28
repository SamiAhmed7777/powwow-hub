"""The production entry point (serve.py), started the way systemd starts it.

Everything here talks to a real child process over a real loopback socket.
"""
import http.client
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import ROOT  # noqa: E402
from powwow import api  # noqa: E402

SETUP_KEY_SHAPE = re.compile(r"^[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}$")
PIN = "246810"
NEW_PIN = "135790"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ServerProcess:
    """python3 serve.py --host 127.0.0.1 --port N --data-dir DIR, started from another directory."""

    def __init__(self):
        self.data_dir = tempfile.TemporaryDirectory()
        self.cwd = tempfile.TemporaryDirectory()
        self.port = free_port()
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "serve.py"), "--host", "127.0.0.1", "--port", str(self.port), "--data-dir", self.data_dir.name],
            cwd=self.cwd.name,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.data_dir.cleanup()
        self.cwd.cleanup()

    def wait_for_health(self) -> dict:
        """Poll /api/health until the server answers; fail with the child's own stderr if it died."""
        deadline = time.monotonic() + 15
        last = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:{}/api/health".format(self.port), timeout=2) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last = exc
                if self.proc.poll() is not None:
                    _, err = self.proc.communicate()
                    text = err.decode("utf-8", "replace")
                    if "Operation not permitted" in text:
                        raise unittest.SkipTest("this sandbox does not allow listening sockets")
                    raise AssertionError("serve.py exited early ({}): {}".format(self.proc.returncode, text))
                time.sleep(0.1)
        raise AssertionError("serve.py never answered on port {}: {}".format(self.port, last))

    def pending_setup_key(self) -> str:
        out = subprocess.run(
            [sys.executable, str(ROOT / "serve.py"), "--data-dir", self.data_dir.name, "--print-setup-key"],
            cwd=self.cwd.name, capture_output=True, text=True, timeout=30,
        )
        if "Operation not permitted" in out.stderr:
            raise unittest.SkipTest("this sandbox does not allow listening sockets")
        assert out.returncode == 0, out.stderr
        return out.stdout.strip()

    def request(self, method, path, body=None, token=None):
        """One HTTP/1.1 request. Returns (status, parsed JSON or None, headers, raw body)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request(method, path, data, headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        parsed = None
        if raw and (resp.getheader("Content-Type") or "").startswith("application/json"):
            parsed = json.loads(raw.decode("utf-8"))
        return resp.status, parsed, dict(resp.getheaders()), raw


class ServeEntryPoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ServerProcess()
        cls.port = cls.server.port

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_answers_health_over_a_real_socket(self):
        health = self.server.wait_for_health()
        # The child was started from another directory: its build fingerprint must
        # still be the one this test process computes for the same tree.
        self.assertEqual(
            health,
            {"ok": True, "app": "Powwow Hub", "version": "1.0.1", "build": api.BUILD, "setup_required": True},
        )
        # The database was created inside --data-dir, not in the working directory.
        self.assertTrue(os.path.exists(os.path.join(self.server.data_dir.name, "powwow.sqlite3")))
        self.assertEqual(os.listdir(self.server.cwd.name), [])

    def test_setup_page_and_assets_are_served(self):
        self.server.wait_for_health()
        status, _, headers, raw = self.server.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", raw)
        self.assertTrue(raw.strip().endswith(b"</html>"))
        self.assertIn("text/html", headers["Content-Type"])
        status, boot, _, _ = self.server.request("GET", "/api/bootstrap")
        # No event yet and no key passed on the command line: the app minted its own
        # one-time setup key, so the first visitor cannot simply claim the instance.
        self.assertEqual((boot["setup_required"], boot["setup_key_required"]), (True, True))
        for path, kind in (("/app.css", "text/css"), ("/js/app.js", "javascript"), ("/vendor/qrcode.mjs", "javascript"), ("/manifest.webmanifest", "json")):
            status, _, headers, raw = self.server.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(kind, headers["Content-Type"], path)
            self.assertTrue(raw, path)

    def test_print_setup_key_reports_the_pending_key(self):
        self.server.wait_for_health()
        self.assertRegex(self.server.pending_setup_key(), SETUP_KEY_SHAPE)

    def test_version_flag(self):
        out = subprocess.run(
            [sys.executable, str(ROOT / "serve.py"), "--version"], cwd=self.server.cwd.name, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(out.returncode, 0)
        self.assertEqual(out.stdout.strip(), "Powwow Hub 1.0.1")
        # The API's version must never drift from the package's: the health
        # endpoint and --version have to agree on what is running.
        from powwow import __version__
        from powwow import api
        self.assertEqual(api.VERSION, __version__)


class LifecycleOverHTTP(unittest.TestCase):
    """One whole event, start to finish, through the production entry point.

    Setup, dancer registration and lookup, staff sign-in, a Grand Entry session,
    check-in, placements and standings, royalty points, a camp's whole
    lifecycle, a vendor's registration and check-in, settings, a PIN change and
    sign-out. The server runs on the real clock, so the session is created half
    an hour ahead.
    """

    def setUp(self):
        self.server.wait_for_health()

    @classmethod
    def setUpClass(cls):
        cls.server = ServerProcess()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def get(self, path, token=None):
        return self.server.request("GET", path, token=token)

    def post(self, path, body=None, token=None):
        return self.server.request("POST", path, body, token=token)

    def test_event_lifecycle(self):
        srv = self.server
        key = srv.pending_setup_key()
        today = datetime.now(timezone.utc).date().isoformat()
        in_half_an_hour = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=30)

        # --- first run: health, setup ------------------------------------- #
        status, health, _, _ = self.get("/api/health")
        self.assertEqual((status, health["setup_required"]), (200, True))
        status, _, _, _ = self.post("/api/setup", {"setup_key": "AAAA-BBBB-CCCC-DDDD", "name": "X", "start_date": today, "end_date": today, "tz": "UTC", "pin": PIN})
        self.assertEqual(status, 403)  # wrong key cannot claim a fresh instance
        status, _, _, _ = self.post(
            "/api/setup",
            {"setup_key": key, "name": "Eagle Creek Test Pow Wow", "location": "Fairgrounds", "start_date": today, "end_date": today, "tz": "UTC", "pin": PIN},
        )
        self.assertEqual(status, 201)
        status, boot, _, _ = self.get("/api/bootstrap")
        self.assertEqual((boot["setup_required"], boot["event"]["name"]), (False, "Eagle Creek Test Pow Wow"))
        categories = [c for c in boot["categories"] if not c["archived"]]
        checkin_points = boot["rules"]["checkin"]
        first_place_points = boot["rules"]["places"]["1"]
        status, _, _, _ = self.post("/api/setup", {"setup_key": key, "name": "Again", "start_date": today, "end_date": today, "tz": "UTC", "pin": PIN})
        self.assertEqual(status, 409)  # setup cannot be replayed

        # --- dancers register themselves ---------------------------------- #
        dancers = []
        for first, last, phone, category in (("Maria", "Whitefeather", "3035550142", categories[0]), ("Derek", "Crow", "3035550188", categories[5])):
            status, data, _, _ = self.post(
                "/api/dancers", {"first_name": first, "last_name": last, "category_id": category["id"], "phone": phone, "affiliation": "Eagle Creek Singers"}
            )
            self.assertEqual(status, 201, data)
            dancers.append(data["dancer"])
        self.assertEqual([d["number"] for d in dancers], [1, 2])
        maria, derek = dancers
        self.assertEqual(maria["category"]["name"], categories[0]["name"])
        status, data, _, _ = self.post("/api/dancers/lookup", {"number": 1, "phone_last4": "0142"})
        self.assertEqual((status, data["dancer"]["name"], data["dancer"]["token"] == maria["token"]), (200, "Maria Whitefeather", True))
        status, _, _, _ = self.post("/api/dancers/lookup", {"number": 1, "phone_last4": "9999"})
        self.assertEqual(status, 404)
        status, data, _, _ = self.get("/api/dancers/{}/pass".format(maria["id"]), token=maria["token"])
        self.assertEqual((status, data["dancer"]["number"], data["points"]), (200, 1, []))
        status, _, _, _ = self.get("/api/dancers/{}/pass".format(maria["id"]), token=derek["token"])
        self.assertEqual(status, 403)  # one pass cannot read another

        # --- staff: sign in, schedule a Grand Entry ----------------------- #
        status, _, _, _ = self.get("/api/staff/summary")
        self.assertEqual(status, 401)
        status, login, _, _ = self.post("/api/staff/session", {"pin": "0000"})
        self.assertEqual(status, 401)
        status, login, _, _ = self.post("/api/staff/session", {"pin": PIN})
        self.assertEqual(status, 200)
        staff, second_device = login["token"], self.post("/api/staff/session", {"pin": PIN})[1]["token"]
        status, data, _, _ = self.post(
            "/api/staff/sessions",
            {"label": "Evening Grand Entry", "date": in_half_an_hour.date().isoformat(), "grand_entry": in_half_an_hour.strftime("%H:%M"), "notes": "Bring blankets for the 49"},
            token=staff,
        )
        self.assertEqual(status, 201, data)
        session_id = data["session"]["id"]
        session = next(s for s in self.get("/api/bootstrap")[1]["sessions"] if s["id"] == session_id)
        self.assertEqual(session["status"], "checkin_open")
        self.assertEqual(session["label"], "Evening Grand Entry")
        status, _, _, _ = self.post("/api/staff/sessions", {"label": "No time", "date": today}, token=staff)
        self.assertEqual(status, 400)

        # --- check-in desk ------------------------------------------------ #
        status, data, _, _ = self.post("/api/staff/checkins", {"dancer_id": maria["id"], "session_id": session_id}, token=staff)
        self.assertIn(status, (200, 201))
        self.assertEqual(data["checkin"]["forced"], False)
        status, _, _, _ = self.post("/api/staff/checkins", {"dancer_id": maria["id"], "session_id": session_id}, token=staff)
        self.assertEqual(status, 409)  # already checked in
        status, _, _, _ = self.post("/api/staff/checkins", {"dancer_id": derek["id"], "session_id": session_id})
        self.assertEqual(status, 401)  # only staff can check dancers in
        status, data, _, _ = self.post("/api/staff/checkins", {"dancer_id": derek["id"], "session_id": session_id}, token=second_device)
        self.assertIn(status, (200, 201))
        status, data, _, _ = self.get("/api/staff/checkins?session_id={}".format(session_id), token=staff)
        self.assertEqual(sorted(c["number"] for c in data["checkins"]), [1, 2])

        # --- points and standings ---------------------------------------- #
        status, standing, _, _ = self.get("/api/standings")
        rows = {row["number"]: row["points"] for cat in standing["categories"] for row in cat["rows"]}
        self.assertEqual((rows[1], rows[2]), (checkin_points, checkin_points))
        status, data, _, _ = self.post(
            "/api/staff/points", {"subject_type": "dancer", "subject_id": maria["id"], "place": 1, "session_id": session_id, "note": "Judges tabulated"}, token=staff
        )
        self.assertEqual(status, 201, data)
        placement = data["entry"]
        status, _, _, _ = self.post(
            "/api/staff/points", {"subject_type": "dancer", "subject_id": maria["id"], "place": 2, "session_id": session_id}, token=staff
        )
        self.assertEqual(status, 409)  # one placement per dancer per session
        status, data, _, _ = self.post(
            "/api/staff/points", {"subject_type": "dancer", "subject_id": derek["id"], "reason": "manual", "points": 2, "note": "Arena director correction"}, token=staff
        )
        self.assertEqual(status, 201, data)
        status, standing, _, _ = self.get("/api/standings")
        rows = {row["number"]: row["points"] for cat in standing["categories"] for row in cat["rows"]}
        self.assertEqual((rows[1], rows[2]), (checkin_points + first_place_points, checkin_points + 2))
        status, data, _, _ = self.server.request("DELETE", "/api/staff/points/{}".format(placement["id"]), token=staff)
        self.assertEqual(status, 200)
        # The ledger is append-only: reversing adds a negative entry that points at
        # the one it cancels and flags the original, so the trail stays readable.
        status, ledger, _, _ = self.get("/api/dancers/{}/points".format(maria["id"]))
        entries = {e["id"]: e for e in ledger["entries"]}
        self.assertTrue(entries[placement["id"]]["reversed"])
        reversal = next(e for e in ledger["entries"] if e["reverses_id"] == placement["id"])
        self.assertEqual((reversal["points"], reversal["reason"]), (-first_place_points, "manual"))
        self.assertEqual(sum(e["points"] for e in ledger["entries"]), checkin_points)
        status, _, _, _ = self.server.request("DELETE", "/api/staff/points/{}".format(placement["id"]), token=staff)
        self.assertEqual(status, 409)  # an entry can be reversed once
        status, standing, _, _ = self.get("/api/standings")
        rows = {row["number"]: row["points"] for cat in standing["categories"] for row in cat["rows"]}
        self.assertEqual((rows[1], rows[2]), (checkin_points, checkin_points + 2))

        # --- royalty ------------------------------------------------------ #
        status, data, _, _ = self.post("/api/staff/royalty", {"name": "Autumn Standing Bear", "title": "Princess"}, token=staff)
        self.assertEqual(status, 200, data)
        princess = data["royalty"]
        status, data, _, _ = self.post(
            "/api/staff/points", {"subject_type": "royalty", "subject_id": princess["id"], "reason": "manual", "points": 4, "note": "Drum contest"}, token=staff
        )
        self.assertEqual(status, 201, data)
        status, standing, _, _ = self.get("/api/standings")
        self.assertEqual([(r["name"], r["points"]) for r in standing["royalty"]], [("Autumn Standing Bear", 4)])

        # --- campsite: register, then the whole status ladder ------------ #
        status, data, _, _ = self.post(
            "/api/campsites", {"lead_name": "Lena Greyeyes", "phone": "3035550177", "party_size": 4, "unit_type": "rv", "unit_detail": "28 ft travel trailer", "power": True, "arrival_date": today, "notes": "Two kids and a dog"}
        )
        self.assertEqual(status, 201, data)
        camp = data["campsite"]
        code = camp["code"]
        self.assertEqual(camp["status"], "registered")
        status, data, _, _ = self.get("/api/campsites/" + code)
        self.assertEqual((status, data["campsite"]["lead_name"], data["campsite"]["phone"]), (200, "Lena Greyeyes", "3035550177"))
        status, data, _, _ = self.get("/api/campsites/ZZZZZZ")
        self.assertEqual(status, 404)
        status, data, _, _ = self.get("/api/staff/campsites?status=registered", token=staff)
        self.assertEqual([c["code"] for c in data["campsites"]], [code])
        camp_id = data["campsites"][0]["id"]
        status, _, _, _ = self.post("/api/staff/campsites/{}/checkout".format(camp_id), token=staff)
        self.assertEqual(status, 409)  # cannot check out before checking in
        for action, expected in (("checkin", "checked_in"), ("checkout", "departed"), ("reopen", "registered"), ("cancel", "cancelled")):
            status, data, _, _ = self.post("/api/staff/campsites/{}/{}".format(camp_id, action), {"spot": "Row B 12"} if action == "checkin" else None, token=staff)
            self.assertEqual(status, 200, (action, data))
            status, data, _, _ = self.get("/api/campsites/" + code)
            self.assertEqual((status, data["campsite"]["status"]), (200, expected))
        self.assertEqual(data["campsite"]["spot"], "Row B 12")

        # --- vendor: register, change, then check-in, out and reopen ------ #
        status, data, _, _ = self.post(
            "/api/vendors",
            {"name": "Eagle Feather Trading", "contact_name": "Ada White", "phone": "4065550177", "vendor_type": "food", "arrival_date": today, "power": True},
        )
        self.assertEqual(status, 201, data)
        vendor = data["vendor"]
        vendor_code = vendor["code"]
        status, _, _, _ = self.post("/api/vendors", {"name": "No phone", "vendor_type": "food", "arrival_date": today})
        self.assertEqual(status, 400)
        status, data, _, _ = self.get("/api/vendors/" + vendor_code)
        self.assertEqual((status, data["vendor"]["name"], data["vendor"]["power"]), (200, "Eagle Feather Trading", True))
        status, data, _, _ = self.server.request("PATCH", "/api/vendors/" + vendor_code, {"spaces": 2})
        self.assertEqual((status, data["vendor"]["spaces"]), (200, 2))
        status, data, _, _ = self.get("/api/staff/vendors?status=registered", token=staff)
        self.assertEqual([v["code"] for v in data["vendors"]], [vendor_code])
        vendor_id = data["vendors"][0]["id"]
        self.assertEqual(data["vendors"][0]["created_by"], "self")
        for action, expected in (("checkin", "checked_in"), ("checkout", "departed"), ("reopen", "registered")):
            status, data, _, _ = self.post(
                "/api/staff/vendors/{}/{}".format(vendor_id, action), {"booth": "B-7"} if action == "checkin" else None, token=staff
            )
            self.assertEqual(status, 200, (action, data))
            status, data, _, _ = self.get("/api/vendors/" + vendor_code)
            self.assertEqual((status, data["vendor"]["status"]), (200, expected))
        self.assertEqual(data["vendor"]["booth"], "B-7")
        status, data, _, _ = self.get("/api/staff/vendors?q=b-7", token=staff)
        self.assertEqual([v["code"] for v in data["vendors"]], [vendor_code])
        status, _, _, _ = self.post("/api/vendors/{}/cancel".format(vendor_code))
        self.assertEqual(status, 200)
        status, _, _, _ = self.post("/api/vendors/{}/cancel".format(vendor_code))
        self.assertEqual(status, 409)  # a cancelled registration cannot be cancelled twice
        status, data, _, _ = self.post(
            "/api/staff/vendors", {"name": "Walk-up Frames", "contact_name": "Cal Blue", "phone": "4065550199", "vendor_type": "art", "arrival_date": today}, token=staff
        )
        self.assertEqual((status, data["vendor"]["created_by"]), (201, "staff"))
        status, _, _, _ = self.get("/api/staff/vendors")
        self.assertEqual(status, 401)  # the vendor list needs a staff token
        status, data, _, _ = self.get("/api/staff/summary", token=staff)
        self.assertEqual((data["campsites"]["cancelled"], data["vendors"]["cancelled"], data["vendors"]["registered"]), (1, 1, 1))

        # --- settings, PIN change, sign-out ------------------------------- #
        status, data, _, _ = self.server.request("PATCH", "/api/staff/event", {"rules": dict(boot["rules"], checkin=4)}, token=staff)
        self.assertEqual((status, data["event"]["rules"]["checkin"]), (200, 4))
        status, data, _, _ = self.post("/api/staff/event/pin", {"pin": NEW_PIN}, token=staff)
        self.assertEqual(status, 200)
        status, _, _, _ = self.get("/api/staff/summary", token=second_device)
        self.assertEqual(status, 401)  # a new PIN signs every other device out
        status, _, _, _ = self.get("/api/staff/summary", token=staff)
        self.assertEqual(status, 200)  # the device that changed it stays signed in
        status, _, _, _ = self.post("/api/staff/session", {"pin": PIN})
        self.assertEqual(status, 401)
        status, data, _, _ = self.post("/api/staff/session", {"pin": NEW_PIN})
        fresh = data["token"]
        status, audit, _, _ = self.get("/api/staff/audit", token=fresh)
        self.assertEqual(status, 200)
        actions = [row["action"] for row in audit["audit"]]
        for expected in ("event.create", "dancer.create", "session.create", "checkin", "points.reverse", "campsite.checkin", "vendor.create", "vendor.checkin", "event.pin_change"):
            self.assertIn(expected, actions, expected)
        status, data, _, _ = self.server.request("DELETE", "/api/staff/session", token=fresh)
        self.assertEqual((status, data), (200, {"ok": True}))
        status, _, _, _ = self.get("/api/staff/summary", token=fresh)
        self.assertEqual(status, 401)

        # --- headers and hardening, on the same process ------------------- #
        status, _, headers, raw = self.get("/")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual((headers["X-Content-Type-Options"], headers["Referrer-Policy"]), ("nosniff", "no-referrer"))
        self.assertNotIn("Server: ", raw.decode("utf-8", "replace"))
        status, _, headers, _ = self.get("/api/health")
        self.assertEqual((headers["X-Content-Type-Options"], headers["Cache-Control"]), ("nosniff", "no-store"))
        status, _, _, _ = self.server.request("GET", "/../etc/passwd")
        self.assertEqual(status, 404)
        status, data, _, _ = self.get("/api/nope")
        self.assertEqual((status, data["error"]["code"]), (404, "not_found"))


if __name__ == "__main__":
    unittest.main()
