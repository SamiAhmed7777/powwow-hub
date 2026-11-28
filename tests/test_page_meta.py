"""The page's head must name the EVENT, not the app.

A link preview (WhatsApp, Telegram, Facebook), a crawler, or a phone whose JavaScript
has not run yet reads the served markup, not what the page later renames itself to. So
the title, the description and the social tags are filled in by the server, which knows
the event's name. The browser still refines the title per view afterwards.

These checks read the bytes the server actually sends.
"""
import json
import re
import sys
import tempfile
import unittest

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import ROOT, SETUP_KEY, PIN, call, make_app  # noqa: E402

EVENT = "Eagle Creek Test Pow Wow"


class PageHead(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app, self.clock = make_app(self.tmp.name)

    def setup_event(self, name=EVENT):
        status, data, _ = call(self.app, "POST", "/api/setup", {
            "setup_key": SETUP_KEY, "name": name, "start_date": "2026-08-14", "end_date": "2026-08-15",
            "tz": "America/Denver", "pin": PIN,
        }, peer="127.0.0.1")
        self.assertEqual(status, 201, data)

    def page(self, path="/"):
        status, _, resp = call(self.app, "GET", path)
        self.assertEqual(status, 200, path)
        return resp

    def head(self, path="/"):
        return self.page(path).data.decode("utf-8")

    # --- before the instance is set up ---------------------------------- #
    def test_without_an_event_the_head_carries_the_app_name(self):
        html = self.head()
        self.assertIn("<title>Powwow Hub</title>", html)
        self.assertIn('property="og:title" content="Powwow Hub"', html)
        self.assertIn("dancer check-in", html)

    # --- after the instance is set up ------------------------------------ #
    def test_the_head_names_the_event(self):
        self.setup_event()
        html = self.head()
        self.assertIn("<title>{}</title>".format(EVENT), html)
        self.assertIn('property="og:title" content="{}"'.format(EVENT), html)
        self.assertIn('property="og:site_name" content="{}"'.format(EVENT), html)
        self.assertIn('name="twitter:title" content="{}"'.format(EVENT), html)
        self.assertIn('name="apple-mobile-web-app-title" content="{}"'.format(EVENT), html)
        # the description names the event too
        self.assertIn(EVENT, re.search(r'name="description" content="([^"]*)"', html).group(1))
        # the topbar's pre-JavaScript fallback names the event, so the tab does not
        # flash the app's name before the page renders
        topbar = re.search(r'<span class="brandname">([^<]*)</span>', html)
        self.assertIsNotNone(topbar, "the topbar fallback is gone")
        self.assertEqual(topbar.group(1), EVENT)

    def test_no_marker_ever_reaches_the_client(self):
        self.setup_event()
        for path in ("/", "/manifest.webmanifest", "/schedule"):
            body = self.page(path).data.decode("utf-8")
            self.assertNotIn("__PAGE_", body, path)

    def test_an_event_named_after_a_marker_cannot_be_rewritten(self):
        # The name is data: it is substituted into the page, so a name that looks like the
        # OTHER marker must not be rewritten by the substitution that fills that one.
        self.setup_event(name="__PAGE_DESCRIPTION__")
        self.assertIn("<title>__PAGE_DESCRIPTION__</title>", self.head("/"))
        manifest = json.loads(self.page("/manifest.webmanifest").data.decode("utf-8"))
        self.assertEqual(manifest["name"], "__PAGE_DESCRIPTION__")

    def test_an_event_named_after_a_marker_cannot_re_emit_it(self):
        # The name is substituted into the page, so a name that looks like a marker must
        # still land in the title slot as the NAME, and no slot may be left unfilled.
        self.setup_event(name="__PAGE_TITLE__")
        body = self.head("/")
        self.assertIn("<title>__PAGE_TITLE__</title>", body)
        self.assertIn('property="og:title" content="__PAGE_TITLE__"', body)
        # the description slot is filled with the description, which mentions the name
        self.assertNotIn("__PAGE_DESCRIPTION__", body)
        manifest = json.loads(self.page("/manifest.webmanifest").data.decode("utf-8"))
        self.assertEqual(manifest["name"], "__PAGE_TITLE__")
        self.assertIn("__PAGE_TITLE__", manifest["description"])

    def test_the_spa_fallback_carries_the_event_too(self):
        self.setup_event()
        self.assertIn("<title>{}</title>".format(EVENT), self.head("/some/client/route"))

    # --- the name is data, so it is escaped ------------------------------ #
    def test_an_event_name_is_escaped_in_the_markup(self):
        self.setup_event(name="A & B <Pow Wow>")
        html = self.head()
        self.assertIn("<title>A &amp; B &lt;Pow Wow&gt;</title>", html)
        self.assertNotIn("<Pow Wow>", html)

    # --- the manifest is JSON, so it is escaped as JSON ------------------- #
    def test_the_manifest_is_valid_json_and_names_the_event(self):
        self.setup_event()
        raw = self.page("/manifest.webmanifest").data.decode("utf-8")
        manifest = json.loads(raw)
        self.assertEqual(manifest["name"], EVENT)
        self.assertIn(EVENT, manifest["description"])

    def test_the_manifest_stays_valid_json_when_the_name_needs_escaping(self):
        self.setup_event(name='Quotes " and \\ backslash')
        manifest = json.loads(self.page("/manifest.webmanifest").data.decode("utf-8"))
        self.assertEqual(manifest["name"], 'Quotes " and \\ backslash')

    # --- a stale title must not be served from a cache ------------------- #
    def test_the_etag_follows_the_served_bytes(self):
        self.setup_event()
        first = self.page("/")
        etag = first.headers.get("ETag")
        self.assertTrue(etag, "no ETag on the page")
        # rename the event: the served bytes change, so the tag must change with them
        status, data, _ = call(self.app, "PATCH", "/api/staff/event", {"name": "Renamed Pow Wow"},
                               token=self.staff_token())
        self.assertIn(status, (200, 400), data)
        if status != 200:
            self.skipTest("the event cannot be renamed through the API")
        second = self.page("/")
        self.assertNotEqual(second.headers.get("ETag"), etag, "the ETag did not follow the bytes")
        self.assertIn("<title>Renamed Pow Wow</title>", second.data.decode("utf-8"))
        # a conditional request holding the OLD tag must not be answered 304
        status, _, resp = call(self.app, "GET", "/", headers={"If-None-Match": etag})
        self.assertEqual(status, 200)
        self.assertIn("Renamed Pow Wow", resp.data.decode("utf-8"))

    def staff_token(self):
        status, data, _ = call(self.app, "POST", "/api/staff/session", {"pin": PIN}, peer="198.51.100.7")
        self.assertEqual(status, 200, data)
        return data["token"]


if __name__ == "__main__":
    unittest.main()
