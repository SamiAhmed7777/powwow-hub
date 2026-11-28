"""Theme tokens must keep text readable in both colour schemes (WCAG AA).

This reads the stylesheet that is actually served (powwow/static/app.css),
pulls the light tokens out of :root and the dark tokens out of the
prefers-color-scheme block, and measures every pairing the components use.

Thresholds (WCAG 2.1): 4.5:1 for text, 3:1 for large text and for the
non-text parts of controls (focus ring, active-tab indicator).
"""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CSS = (ROOT / "powwow" / "static" / "app.css").read_text(encoding="utf-8")

# text-token, background-token. Measured in the light and in the dark theme.
TEXT_PAIRS = [
    # Running text: page, cards, inputs, buttons, tables.
    ("ink", "bg"),
    ("ink", "surface"),
    ("ink", "surface-2"),
    # Secondary text: hints, labels, counts, placeholders, default chips.
    ("ink-2", "bg"),
    ("ink-2", "surface"),
    ("ink-2", "surface-2"),
    # Links and ghost buttons.
    ("accent", "bg"),
    ("accent", "surface"),
    ("accent", "surface-2"),
    # Brand text: event name, big contestant number, countdown, active tab.
    ("brand", "bg"),
    ("brand", "surface"),
    ("brand", "surface-2"),
    ("brand", "tab-bg"),
    ("tab-ink", "tab-bg"),
    # Filled controls: primary/ok/danger buttons, brand chips, selected tab.
    ("brand-ink", "brand"),
    ("brand-ink", "ok"),
    ("brand-ink", "danger"),
    # Plain toast (ink background).
    ("bg", "ink"),
    # Status chips and callouts.
    ("ok", "ok-bg"),
    ("warn", "warn-bg"),
    ("danger", "danger-bg"),
    ("info", "info-bg"),
    # Status-coloured plain text on cards (ledger deltas, offline badge).
    ("ok", "surface"),
    ("danger", "surface"),
    ("ink-2", "tab-bg"),
]

# Large text (>= 24px, or 18.66px bold): only 3:1 is required, but these are
# listed so a future token change that breaks them is still caught.
LARGE_TEXT_PAIRS = [
    ("ink", "surface"),
    ("brand", "surface"),
]

# Non-text: control boundaries must stand out from their surface (WCAG 1.4.11).
# --line is decorative only (dividers, card and QR tile edges), so it is not listed.
NON_TEXT_PAIRS = [
    ("ink-2", "surface"),  # input, select and textarea border
    ("accent", "surface"),  # focus ring, "next session" edge
    ("accent", "surface-2"),
    ("brand", "tab-bg"),  # active tab indicator
]


THEMES = ("light", "dark")


def parse_tokens(css: str) -> dict:
    """Return {"light": {...}, "dark": {...}, "dark_keys": {...}} from the stylesheet."""
    light_block = re.search(r":root\s*\{(.*?)\n\}", css, re.S)
    # The dark scheme follows the reader's choice: the boot script sets data-theme on <html>
    # before the first paint, so the dark tokens hang off that attribute rather than off a
    # media query.
    dark_block = re.search(r':root\[data-theme="dark"\]\s*\{(.*?)\n\}', css, re.S)
    if not light_block or not dark_block:
        raise AssertionError("could not find the :root and dark token blocks in app.css")
    if "prefers-color-scheme" in css:
        raise AssertionError("app.css still decides the scheme from the system, not the reader")
    light = {k: v.strip() for k, v in re.findall(r"--([a-z0-9-]+):\s*([^;]+);", light_block.group(1))}
    declared = {k: v.strip() for k, v in re.findall(r"--([a-z0-9-]+):\s*([^;]+);", dark_block.group(1))}
    dark = dict(light)
    dark.update(declared)
    return {"light": light, "dark": dark, "dark_keys": set(declared)}


def luminance(hex_color: str) -> float:
    value = hex_color.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        raise ValueError("expected a 6-digit hex colour, got %r" % hex_color)
    channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(fg: str, bg: str) -> float:
    a, b = luminance(fg), luminance(bg)
    lighter, darker = max(a, b), min(a, b)
    return (lighter + 0.05) / (darker + 0.05)


def failings(pairs, theme, minimum):
    out = []
    for fg, bg in pairs:
        try:
            ratio = contrast(theme[fg], theme[bg])
        except (KeyError, ValueError) as exc:
            out.append((fg, bg, None, "unmeasurable: %s" % exc))
            continue
        if ratio < minimum:
            out.append((fg, bg, ratio, "%s on %s is %.2f:1, needs %.1f:1" % (fg, bg, ratio, minimum)))
    return out


def resolve(tokens: dict) -> dict:
    """A token may forward to another token (``var(--brand)``). Resolve it to the value it points
    at, so a measurement sees the colour the browser actually paints. A cycle stops at the first
    repeat, and an unknown reference keeps its literal text (which the measurement then reports
    as unmeasurable rather than silently accepting)."""
    out = {}
    for name, value in tokens.items():
        seen = set()
        current = value
        while isinstance(current, str) and current.strip().startswith("var("):
            match = re.fullmatch(r"var\(--([a-z0-9-]+)\)", current.strip())
            if not match or match.group(1) in seen:
                break
            seen.add(match.group(1))
            target = tokens.get(match.group(1))
            if target is None:
                break
            current = target
        out[name] = current
    return out


class TestContrast(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.themes = parse_tokens(CSS)
        # The measured palette: forwarded tokens resolved to the colour the browser paints.
        cls.painted = {"light": resolve(cls.themes["light"]), "dark": resolve(cls.themes["dark"])}

    def test_accent_is_the_brand_red(self):
        """Links, the focus ring and the "next session" edge take the brand's red.

        The accent forwards to --brand instead of repeating a hex, so the two can never drift
        apart on the next palette retune: one token decides both.
        """
        for scheme in THEMES:
            self.assertEqual(self.themes[scheme]["accent"], "var(--brand)",
                             "%s theme: --accent does not forward to --brand" % scheme)
            self.assertEqual(self.painted[scheme]["accent"], self.painted[scheme]["brand"],
                             "%s theme: the painted accent is not the brand colour" % scheme)

    def test_dark_theme_overrides_every_colour_token(self):
        # A colour token the dark block forgets would keep its light value on a
        # dark surface, so every colour token must be re-declared there.
        light = self.themes["light"]
        # --qr-paper is the one exception: it must stay pure white in both themes.
        colour_tokens = {k for k, v in light.items() if v.startswith("#")} - {"qr-paper"}
        missing = colour_tokens - self.themes["dark_keys"]
        self.assertEqual(set(), missing, "dark block does not re-declare: %r" % sorted(missing))
        for name in colour_tokens:
            value = self.themes["dark"][name]
            self.assertTrue(re.fullmatch(r"#[0-9a-fA-F]{6}", value), "dark --%s is not a 6-digit hex colour: %r" % (name, value))
        # The QR paper stays pure white so scanners read the code in both themes.
        self.assertEqual("#ffffff", light["qr-paper"])
        self.assertEqual("#ffffff", self.themes["dark"]["qr-paper"])
        # A token that FORWARDS to another one needs no dark declaration: it follows whatever the
        # dark block sets the target to, which is the point of forwarding.
        for name, value in light.items():
            if isinstance(value, str) and value.strip().startswith("var("):
                target = re.fullmatch(r"var\(--([a-z0-9-]+)\)", value.strip()).group(1)
                self.assertIn(target, self.themes["dark_keys"],
                              "light --%s forwards to --%s, which the dark block never declares" % (name, target))

    def test_text_pairs_in_both_themes(self):
        for scheme in THEMES:
            problems = failings(TEXT_PAIRS, self.painted[scheme], 4.5)
            self.assertEqual([], problems, "%s theme:\n%s" % (scheme, "\n".join(p[3] for p in problems)))

    def test_large_text_pairs_in_both_themes(self):
        for scheme in THEMES:
            problems = failings(LARGE_TEXT_PAIRS, self.painted[scheme], 3.0)
            self.assertEqual([], problems, "%s theme:\n%s" % (scheme, "\n".join(p[3] for p in problems)))

    def test_control_outlines_in_both_themes(self):
        for scheme in THEMES:
            problems = failings(NON_TEXT_PAIRS, self.painted[scheme], 3.0)
            self.assertEqual([], problems, "%s theme:\n%s" % (scheme, "\n".join(p[3] for p in problems)))

    def test_every_colour_in_the_rules_is_a_token(self):
        """No hex or rgb() literal outside the two token blocks."""
        rules = CSS.split("*, *::before, *::after", 1)[-1]
        rules = re.sub(r"/\*.*?\*/", "", rules, flags=re.S)
        literals = re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", rules)
        self.assertEqual([], literals, "colours hard-coded outside the token blocks: %r" % literals[:10])

    def test_every_token_the_rules_use_is_defined(self):
        used = set(re.findall(r"var\(--([a-z0-9-]+)", CSS))
        defined = set(self.themes["light"])
        self.assertEqual(set(), used - defined, "used but not defined: %r" % sorted(used - defined))


if __name__ == "__main__":
    unittest.main()
