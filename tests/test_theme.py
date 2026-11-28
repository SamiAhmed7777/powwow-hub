"""The theme toggle: the reader chooses light or dark, and the choice holds.

These read the files that ship. The browser is the real proof (a test that clicks
the button), and these hold the parts that must not drift: the boot script and the
module must agree on the key, the stylesheet must hang the dark scheme off the
attribute, and the button must be in the top bar with a name a screen reader can
read out.
"""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
CSS = ROOT / "powwow" / "static" / "app.css"
HTML = ROOT / "powwow" / "static" / "index.html"
APPJS = ROOT / "powwow" / "static" / "js" / "app.js"
THEMEJS = ROOT / "powwow" / "static" / "js" / "theme.js"
BOOTJS = ROOT / "powwow" / "static" / "js" / "theme-boot.js"


class TestThemeToggle(unittest.TestCase):
    def setUp(self):
        self.css = CSS.read_text(encoding="utf-8")
        self.html = HTML.read_text(encoding="utf-8")
        self.appjs = APPJS.read_text(encoding="utf-8")
        self.themejs = THEMEJS.read_text(encoding="utf-8")

    def test_the_dark_scheme_hangs_off_the_attribute_not_the_system(self):
        self.assertIn(':root[data-theme="dark"]', self.css)
        self.assertNotIn("prefers-color-scheme", self.css)

    def test_the_boot_script_sets_the_theme_before_the_first_paint(self):
        head = self.html.split("</head>")[0]
        tag = re.search(r'<script src="(/js/theme-boot.js)"></script>', head)
        self.assertIsNotNone(tag, "the page head must load the boot script")
        body = BOOTJS.read_text(encoding="utf-8")
        self.assertNotIn("<script>", self.html, "the app sends script-src 'self', so inline code does not run")
        self.assertIn("data-theme", body)
        self.assertIn("matchMedia", body, "with no saved choice, the system decides")
        self.assertLess(
            head.index('href="/app.css"'), head.index(tag.group(1)),
            "the boot script must come after the stylesheet, so the tokens it reads are loaded")
        self.assertNotIn("defer", tag.group(0), "the boot script must run before the page renders")
        self.assertNotIn("async", tag.group(0), "the boot script must run before the page renders")

    def test_the_boot_script_and_the_module_use_the_same_key(self):
        key_match = re.search(r"THEME_KEY = '([^']+)'", self.themejs)
        self.assertIsNotNone(key_match)
        key = key_match.group(1)
        self.assertIn("'%s'" % key, BOOTJS.read_text(encoding="utf-8"))

    def test_the_button_is_in_the_top_bar_with_a_readable_name(self):
        self.assertIn("themeToggleHtml()", self.appjs)
        self.assertIn("topbar.innerHTML", self.appjs)
        html = re.search(r"return `<button class=\"theme-toggle\".*?</button>`;", self.themejs, re.S)
        self.assertIsNotNone(html)
        self.assertIn("aria-label", html.group(0))
        self.assertIn('type="button"', html.group(0))

    def test_the_label_says_which_way_the_toggle_goes(self):
        self.assertIn("'Switch to light theme'", self.themejs)
        self.assertIn("'Switch to dark theme'", self.themejs)

    def test_the_choice_is_kept_and_the_browser_chrome_follows(self):
        self.assertIn("localStorage.setItem", self.themejs)
        self.assertIn("meta[name=theme-color]", self.themejs)

    def test_the_browser_chrome_colour_follows_the_page_not_a_written_hex(self):
        self.assertIn("--bg", self.themejs)
        self.assertIn("--bg", BOOTJS.read_text(encoding="utf-8"))

    def test_a_reader_who_has_not_chosen_keeps_following_the_system(self):
        self.assertIn("prefers-color-scheme: dark", self.themejs)
        self.assertIn("followSystem", self.themejs)

    def test_the_button_is_clicked_through_a_listener_not_an_inline_handler(self):
        self.assertIn("addEventListener('click'", self.appjs)
        self.assertNotIn("onclick", self.appjs)

    def test_the_button_has_a_focus_ring(self):
        self.assertIn(".theme-toggle:focus-visible", self.css)

    def test_the_icons_are_drawn_not_fetched(self):
        self.assertIn("<svg", self.themejs)
        self.assertNotIn("http", self.themejs)


if __name__ == "__main__":
    unittest.main()
