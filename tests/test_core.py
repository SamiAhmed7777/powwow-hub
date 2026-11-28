"""Unit tests for the pure domain logic (no server, no database)."""
import re
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import ROOT  # noqa: E402

sys.path.insert(0, str(ROOT))
from powwow import core  # noqa: E402
from powwow.core import ApiError  # noqa: E402


def raises(test, code, fn, *args, **kwargs):
    with test.assertRaises(ApiError) as ctx:
        fn(*args, **kwargs)
    test.assertEqual(ctx.exception.status, 400)
    test.assertEqual(ctx.exception.code, code)
    return ctx.exception


class Validation(unittest.TestCase):
    def test_clean_text_strips_and_collapses(self):
        self.assertEqual(core.clean_text("  Maria   Two\nRivers ", "x", max_len=20), "Maria Two Rivers")

    def test_clean_text_required(self):
        raises(self, "missing", core.clean_text, "   ", "first_name", max_len=5, required=True)
        raises(self, "missing", core.clean_text, None, "first_name", max_len=5, required=True)

    def test_clean_text_length_bounds(self):
        raises(self, "too_long", core.clean_text, "abcdef", "x", max_len=5)
        raises(self, "invalid", core.clean_text, "ab", "x", max_len=5, min_len=3)

    def test_clean_text_rejects_non_text(self):
        raises(self, "invalid", core.clean_text, 12, "x", max_len=5)
        raises(self, "invalid", core.clean_text, ["a"], "x", max_len=5)

    def test_clean_text_rejects_control_characters(self):
        raises(self, "invalid", core.clean_text, "a\x00b", "x", max_len=5)
        raises(self, "invalid", core.clean_text, "a\x7f", "x", max_len=5)
        self.assertEqual(core.clean_text("a\tb", "x", max_len=5), "a b")

    def test_clean_phone_keeps_digits_only(self):
        self.assertEqual(core.clean_phone("(406) 555-0100"), "4065550100")
        self.assertEqual(core.clean_phone(""), "")
        self.assertEqual(core.clean_phone(None), "")
        self.assertEqual(core.clean_phone("5551234"), "5551234")
        raises(self, "invalid", core.clean_phone, "555-010", "phone")
        raises(self, "invalid", core.clean_phone, "1" * 16, "phone")
        raises(self, "invalid", core.clean_phone, "", "phone", required=True)
        raises(self, "invalid", core.clean_phone, 4065550100, "phone")

    def test_clean_int_is_strict(self):
        raises(self, "invalid", core.clean_int, True, "n", lo=0, hi=5)
        raises(self, "invalid", core.clean_int, "3", "n", lo=0, hi=5)
        raises(self, "invalid", core.clean_int, 3.5, "n", lo=0, hi=5)
        raises(self, "out_of_range", core.clean_int, 6, "n", lo=0, hi=5)
        raises(self, "missing", core.clean_int, None, "n", lo=0, hi=5)
        self.assertEqual(core.clean_int(3.0, "n", lo=0, hi=5), 3)
        self.assertIsNone(core.clean_int(None, "n", lo=0, hi=5, required=False))
        self.assertEqual(core.clean_int("", "n", lo=0, hi=5, required=False, default=2), 2)

    def test_clean_bool(self):
        self.assertIs(core.clean_bool(True, "f"), True)
        self.assertIs(core.clean_bool(None, "f"), False)
        raises(self, "invalid", core.clean_bool, "yes", "f")
        raises(self, "invalid", core.clean_bool, 1, "f")

    def test_clean_choice(self):
        self.assertEqual(core.clean_choice("tent", "unit_type", core.UNIT_TYPES), "tent")
        raises(self, "invalid", core.clean_choice, "castle", "unit_type", core.UNIT_TYPES)
        raises(self, "missing", core.clean_choice, None, "unit_type", core.UNIT_TYPES)

    def test_clean_date(self):
        self.assertEqual(core.clean_date("2026-08-14", "d"), "2026-08-14")
        raises(self, "invalid", core.clean_date, "2026-02-30", "d")
        raises(self, "invalid", core.clean_date, "08/14/2026", "d")
        raises(self, "invalid", core.clean_date, 20260814, "d")

    def test_clean_time(self):
        self.assertEqual(core.clean_time("19:00", "t"), "19:00")
        raises(self, "invalid", core.clean_time, "7:00", "t")
        raises(self, "invalid", core.clean_time, "24:00", "t")
        raises(self, "invalid", core.clean_time, "19:60", "t")

    def test_clean_tz(self):
        self.assertEqual(core.clean_tz("America/Denver"), "America/Denver")
        raises(self, "invalid", core.clean_tz, "Mars/Olympus")
        raises(self, "invalid", core.clean_tz, "UTC+2")

    def test_clean_pin(self):
        self.assertEqual(core.clean_pin("1234"), "1234")
        self.assertEqual(core.clean_pin("1234567890"), "1234567890")
        raises(self, "invalid", core.clean_pin, "123")
        raises(self, "invalid", core.clean_pin, "12345678901")
        raises(self, "invalid", core.clean_pin, "12a4")

    def test_clean_rules_defaults_and_order(self):
        rules = core.clean_rules({"places": {"3": 1, "1": 5, "2": 3}})
        self.assertEqual(list(rules["places"].items()), [("1", 5), ("2", 3), ("3", 1)])
        self.assertEqual(rules["checkin"], 5)
        self.assertEqual(rules["checkin_opens_min"], 120)
        self.assertEqual(rules["checkin_closes_min"], 60)

    def test_clean_rules_rejects_bad_values(self):
        raises(self, "invalid", core.clean_rules, [])
        raises(self, "invalid", core.clean_rules, {"places": {}})
        raises(self, "out_of_range", core.clean_rules, {"places": {"0": 5}})
        raises(self, "invalid", core.clean_rules, {"places": {"first": 5}})
        raises(self, "out_of_range", core.clean_rules, {"checkin": -1})
        raises(self, "out_of_range", core.clean_rules, {"checkin_closes_min": 999})


class TimeRules(unittest.TestCase):
    tz = ZoneInfo("America/Denver")
    rules = core.DEFAULT_RULES
    session = {"id": 1, "label": "Afternoon", "date": "2026-08-14", "grand_entry": "13:00"}

    def test_times_follow_local_zone(self):
        t = core.session_times(self.session, self.rules, self.tz)  # MDT = UTC-6 in August
        self.assertEqual(core.utc_now_iso(t["starts"]), "2026-08-14T19:00:00Z")
        self.assertEqual(core.utc_now_iso(t["opens"]), "2026-08-14T17:00:00Z")
        self.assertEqual(core.utc_now_iso(t["closes"]), "2026-08-14T20:00:00Z")

    def test_winter_uses_standard_offset(self):
        t = core.session_times(dict(self.session, date="2026-01-10"), self.rules, self.tz)  # MST = UTC-7
        self.assertEqual(core.utc_now_iso(t["starts"]), "2026-01-10T20:00:00Z")

    def test_status_boundaries(self):
        at = lambda h, m, s=0: datetime(2026, 8, 14, h, m, s, tzinfo=timezone.utc)  # noqa: E731
        self.assertEqual(core.session_status(self.session, self.rules, self.tz, at(16, 59, 59)), "upcoming")
        self.assertEqual(core.session_status(self.session, self.rules, self.tz, at(17, 0)), "checkin_open")
        self.assertEqual(core.session_status(self.session, self.rules, self.tz, at(18, 59, 59)), "checkin_open")
        self.assertEqual(core.session_status(self.session, self.rules, self.tz, at(19, 0)), "live")
        self.assertEqual(core.session_status(self.session, self.rules, self.tz, at(19, 59, 59)), "live")
        self.assertEqual(core.session_status(self.session, self.rules, self.tz, at(20, 0)), "closed")

    def test_pick_active_session_prefers_live_then_upcoming_then_recent(self):
        rules, tz = self.rules, self.tz
        sessions = [
            {"id": 1, "date": "2026-08-14", "grand_entry": "13:00"},
            {"id": 2, "date": "2026-08-14", "grand_entry": "19:00"},
            {"id": 3, "date": "2026-08-15", "grand_entry": "13:00"},
        ]
        at = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
        self.assertEqual(core.pick_active_session(sessions, rules, tz, at(2026, 8, 14, 18, 30)), 1)
        self.assertEqual(core.pick_active_session(sessions, rules, tz, at(2026, 8, 14, 12, 0)), 1)  # next upcoming
        self.assertEqual(core.pick_active_session(sessions, rules, tz, at(2026, 8, 14, 21, 0)), 2)  # evening upcoming
        self.assertEqual(core.pick_active_session(sessions, rules, tz, at(2026, 8, 16, 12, 0)), 3)  # all over: most recent
        self.assertIsNone(core.pick_active_session([], rules, tz, at(2026, 8, 14, 12, 0)))

    def test_event_days(self):
        self.assertEqual(core.event_days("2026-08-14", "2026-08-16"), ["2026-08-14", "2026-08-15", "2026-08-16"])
        self.assertEqual(core.event_days("2026-08-14", "2026-08-14"), ["2026-08-14"])
        raises(self, "invalid", core.event_days, "2026-08-16", "2026-08-14")

    def test_default_sessions(self):
        sessions = core.default_sessions("2026-08-14", "2026-08-16")
        self.assertEqual(len(sessions), 6)
        self.assertEqual((sessions[0]["label"], sessions[0]["grand_entry"]), ("Afternoon Session", "13:00"))
        self.assertEqual((sessions[1]["label"], sessions[1]["grand_entry"]), ("Evening Session", "19:00"))

    def test_styles_add_chicken_dance_and_specials(self):
        self.assertEqual(
            core.STYLES["M"],
            ("Northern Traditional", "Southern Traditional", "Grass Dance", "Fancy Dance", "Chicken Dance", "Specials"),
        )
        self.assertEqual(
            core.STYLES["W"],
            ("Northern Traditional", "Southern Traditional", "Jingle Dress", "Fancy Shawl", "Specials"),
        )

    def test_starter_categories_add_chicken_dance_and_specials(self):
        categories = core.default_categories()
        # Counted by hand, not from the code: 4 age groups x (6 Men's + 5 Women's styles) + Tiny Tots.
        self.assertEqual(len(categories), 45)
        self.assertEqual(len({c["name"] for c in categories}), 45)
        self.assertEqual([c["sort_order"] for c in categories], list(range(45)))
        self.assertEqual(categories[-1]["name"], "Tiny Tots")
        names = [c["name"] for c in categories]
        for age in ("Golden Age", "Adult", "Teen", "Junior"):
            self.assertIn("{} Men's Chicken Dance".format(age), names)
            self.assertIn("{} Men's Specials".format(age), names)
            self.assertIn("{} Women's Specials".format(age), names)
        self.assertNotIn("Adult Women's Chicken Dance", names)
        self.assertNotIn("Tiny Tots Specials", names)

    def test_starter_categories_list_each_division_in_style_order(self):
        categories = core.default_categories()
        adult = [(c["division"], c["style"]) for c in categories if c["age_group"] == "Adult (18-54)"]
        self.assertEqual(
            adult,
            [
                ("Men's", "Northern Traditional"),
                ("Men's", "Southern Traditional"),
                ("Men's", "Grass Dance"),
                ("Men's", "Fancy Dance"),
                ("Men's", "Chicken Dance"),
                ("Men's", "Specials"),
                ("Women's", "Northern Traditional"),
                ("Women's", "Southern Traditional"),
                ("Women's", "Jingle Dress"),
                ("Women's", "Fancy Shawl"),
                ("Women's", "Specials"),
            ],
        )


class Secrets(unittest.TestCase):
    def test_pin_hash_roundtrip(self):
        with mock.patch.object(core, "PIN_ITERATIONS", 1000):
            salt, digest = core.hash_pin("246810")
            self.assertTrue(core.verify_pin("246810", salt, digest, core.PIN_ITERATIONS))
            self.assertFalse(core.verify_pin("246811", salt, digest, core.PIN_ITERATIONS))
            self.assertFalse(core.verify_pin("246810", "not-base64!", digest, core.PIN_ITERATIONS))
        self.assertEqual(core.PIN_ITERATIONS, 200_000)

    def test_each_pin_hash_is_salted(self):
        with mock.patch.object(core, "PIN_ITERATIONS", 1000):
            a = core.hash_pin("1234")
            b = core.hash_pin("1234")
        self.assertNotEqual(a[0], b[0])
        self.assertNotEqual(a[1], b[1])

    def test_setup_key_format(self):
        for _ in range(20):
            self.assertRegex(core.format_setup_key(), r"^[A-Z2-9]{4}(-[A-Z2-9]{4}){2}$")

    def test_random_code_alphabet(self):
        self.assertEqual(len(core.random_code(6)), 6)
        for _ in range(50):
            self.assertRegex(core.random_code(6), r"^[A-Z2-9]{6}$")

    def test_qr_payload_roundtrip(self):
        self.assertEqual(core.qr_payload("dancer", 12), "PWH1-D-12")
        self.assertEqual(core.qr_payload("campsite", "AB234C"), "PWH1-C-AB234C")
        self.assertEqual(core.parse_qr("PWH1-D-12"), {"kind": "dancer", "number": 12})
        self.assertEqual(core.parse_qr(" pwh1-c-ab234c\n"), {"kind": "campsite", "code": "AB234C"})
        with self.assertRaises(ValueError):
            core.qr_payload("royalty", 1)

    def test_qr_parse_rejects_junk(self):
        for junk in (
            "",
            None,
            "12",
            "PWH1-D-",
            "PWH1-D-01",
            "PWH1-X-12",
            "PWH2-D-12",
            "PWH1-D-1234567",
            "PWH1-C-12345",
            "PWH1-C-123456",
            "https://example.com/PWH1-D-12",
        ):
            self.assertIsNone(core.parse_qr(junk), junk)

    def test_vendor_qr_roundtrip(self):
        self.assertEqual(core.qr_payload("vendor", "AB234C"), "PWH1-V-AB234C")
        self.assertEqual(core.parse_qr("PWH1-V-AB234C"), {"kind": "vendor", "code": "AB234C"})
        self.assertEqual(core.parse_qr(" pwh1-v-ab234c\n"), {"kind": "vendor", "code": "AB234C"})

    def test_drum_group_qr_roundtrip(self):
        self.assertEqual(core.qr_payload("drum_group", "AB234C"), "PWH1-G-AB234C")
        self.assertEqual(core.parse_qr("PWH1-G-AB234C"), {"kind": "drum_group", "code": "AB234C"})
        self.assertEqual(core.parse_qr(" pwh1-g-ab234c\n"), {"kind": "drum_group", "code": "AB234C"})
        self.assertEqual(core.parse_qr(core.qr_payload("drum_group", "246829")), {"kind": "drum_group", "code": "246829"})
        # A group carries a code, never a contestant number.
        self.assertIsNone(core.parse_qr("PWH1-G-12"))

    def test_qr_parse_accepts_all_digit_codes(self):
        # The code alphabet is the digits 2-9 and capital letters, so one code
        # in 4096 is all digits. It is still a code: the kind letter says so.
        self.assertEqual(core.parse_qr(core.qr_payload("campsite", "234567")), {"kind": "campsite", "code": "234567"})
        self.assertEqual(core.parse_qr(core.qr_payload("vendor", "246829")), {"kind": "vendor", "code": "246829"})

    def test_qr_parse_is_plain_ascii_like_the_browser(self):
        # Only ASCII spaces, tabs and line breaks are trimmed, and only ASCII
        # digits and capitals are read: exactly what the browser-side parser does.
        self.assertEqual(core.parse_qr(" \tPWH1-D-12\r\n"), {"kind": "dancer", "number": 12})
        for text in ("PWH1-D-1\u0662", "\ufeffPWH1-D-12", "PWH1-D-12\u00a0", "\x1cPWH1-D-12", "PWH1-D-12\x85"):
            self.assertIsNone(core.parse_qr(text), repr(text))


class Standings(unittest.TestCase):
    def test_assign_ranks_competition_style(self):
        rows = [
            {"id": 1, "number": 7, "name": "b", "points": 5},
            {"id": 2, "number": 3, "name": "a", "points": 10},
            {"id": 3, "number": 9, "name": "c", "points": 5},
            {"id": 4, "number": 4, "name": "d", "points": 0},
        ]
        ranked = core.assign_ranks(rows)
        self.assertEqual([(r["id"], r["rank"]) for r in ranked], [(2, 1), (1, 2), (3, 2), (4, 4)])

    def test_points_for_place(self):
        self.assertEqual(core.points_for_place(core.DEFAULT_RULES, 1), 5)
        self.assertEqual(core.points_for_place(core.DEFAULT_RULES, 4), 0)


class ErrorShape(unittest.TestCase):
    def test_payload(self):
        err = ApiError(409, "outside_window", "Not yet", opens_at="x")
        self.assertEqual(err.payload(), {"error": {"code": "outside_window", "message": "Not yet", "opens_at": "x"}})


if __name__ == "__main__":
    unittest.main()
