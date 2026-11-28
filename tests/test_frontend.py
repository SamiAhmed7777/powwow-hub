"""The browser side, checked from this suite without a browser.

Node runs the pass-code grammar in static/js/qr.js on the same inputs as the
server's own. The shell's wiring (tabs, routes, exported views, activity-log
labels, inline style) is read from the source files that ship. The pages
themselves are exercised in a real browser; these tests catch a broken wire
before it reaches one.
"""
import json
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import ROOT  # noqa: E402

from powwow import core  # noqa: E402

STATIC = ROOT / "powwow" / "static"
NODE = shutil.which("node")

# What the browser reads, and what the server is given for it. A link form is
# unwrapped on the phone before its payload reaches the server.
SHARED = [
    ("PWH1-D-12", "PWH1-D-12"),
    ("PWH-D-1", "PWH-D-1"),
    ("PWH1-D-123456", "PWH1-D-123456"),
    ("PWH1-D-012", "PWH1-D-012"),  # no leading zero
    ("PWH1-D-1234567", "PWH1-D-1234567"),  # more than six digits
    ("PWH1-D-AB2345", "PWH1-D-AB2345"),  # a dancer carries a number, never a code
    ("PWH1-C-K7PW2X", "PWH1-C-K7PW2X"),
    ("PWH-C-234567", "PWH-C-234567"),  # the kind letter makes an all-digit code a code
    ("PWH1-C-123456", "PWH1-C-123456"),
    ("PWH1-V-246829", "PWH1-V-246829"),
    ("PWH-V-ABC234", "PWH-V-ABC234"),
    ("PWH1-G-246829", "PWH1-G-246829"),
    ("PWH-G-ABC234", "PWH-G-ABC234"),
    ("PWH1-G-12", "PWH1-G-12"),  # a drum group carries a code, not a number
    ("  pwh1-v-bc7234  ", "  pwh1-v-bc7234  "),  # case and surrounding space do not matter
    ("PWH1-V-12", "PWH1-V-12"),  # too short to be a code
    ("PWH-C-23456", "PWH-C-23456"),
    ("PWH-C-ABC10D", "PWH-C-ABC10D"),  # 0 and 1 are not code characters
    ("PWH-X-123456", "PWH-X-123456"),
    ("PWH1-C-ABCDEFG", "PWH1-C-ABCDEFG"),
    ("PWH1-D-12 extra", "PWH1-D-12 extra"),
    ("", ""),
    (" \tPWH1-C-234567\r\n", " \tPWH1-C-234567\r\n"),  # ordinary typing around a code is forgiven
    ("PWH1-D-1\u0662", "PWH1-D-1\u0662"),  # a number is ASCII digits only
    ("\ufeffPWH1-D-12", "\ufeffPWH1-D-12"),  # a byte-order mark is not trimmed
    ("PWH1-D-12\u00a0", "PWH1-D-12\u00a0"),  # nor a no-break space
    ("\x1cPWH1-D-12", "\x1cPWH1-D-12"),  # nor a control character
    ("https://powwow.sami/#/staffcheckin?s=PWH1-D-12", "PWH1-D-12"),
    ("https://powwow.sami/app/#/staffcamps?s=PWH1-C-234567", "PWH1-C-234567"),
    ("https://powwow.sami/#/staffvendors?s=PWH1-V-246829", "PWH1-V-246829"),
]

# Links that lead anywhere but a staff scan page are not unwrapped: opening one
# must not act on the code it carries.
OTHER_PAGE_LINKS = [
    "https://powwow.sami/#/schedule?s=PWH1-D-12",
    "https://powwow.sami/#/pass?s=PWH1-C-234567",
    "https://powwow.sami/#/vendors?s=PWH1-V-246829",
    "https://powwow.sami/#/drums?s=PWH1-G-246829",
]

# (builder in qr.js, argument, server kind, staff page its link opens)
BUILT = [
    ("dancerPayload", 12, "dancer", "staffcheckin"),
    ("campsitePayload", "234567", "campsite", "staffcamps"),
    ("vendorPayload", "246829", "vendor", "staffvendors"),
    ("vendorPayload", "BC7234", "vendor", "staffvendors"),
    ("drumGroupPayload", "246829", "drum_group", "staffdrums"),
]

# Runs inside the repository root: reads a JSON list on stdin, prints JSON.
GRAMMAR_SCRIPT = r"""
import fs from 'node:fs';
const qr = await import('./powwow/static/js/qr.js');
const out = [];
for (const item of JSON.parse(fs.readFileSync(0, 'utf8'))) {
  if (item.web === undefined) {
    out.push({ parsed: qr.parseQr(item.text) });
    continue;
  }
  globalThis.window = item.web
    ? { location: { protocol: 'https:', origin: 'https://powwow.sami', pathname: item.path } }
    : { location: { protocol: 'file:', origin: 'null', pathname: '/x/index.html' } };
  let built;
  try {
    built = qr[item.build](item.arg);
  } catch (err) {
    built = 'ERROR ' + err;
  }
  out.push({ built, parsed: qr.parseQr(built) });
}
process.stdout.write(JSON.stringify(out));
"""


def run_grammar(items):
    if not NODE:
        raise unittest.SkipTest("node is not installed on this machine")
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", GRAMMAR_SCRIPT],
        cwd=str(ROOT),
        input=json.dumps(items),
        capture_output=True,
        text=True,
        timeout=120,
    )
    # A failed import or a crash must read as a test failure, not as a hang.
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout)


class TestPassCodeGrammar(unittest.TestCase):
    def test_browser_and_server_read_the_same_pass_codes(self):
        items = [{"text": text} for text, _ in SHARED] + [{"text": link} for link in OTHER_PAGE_LINKS]
        results = run_grammar(items)
        recognised = 0
        for item, result in zip(items, results):
            if item["text"] in OTHER_PAGE_LINKS:
                self.assertIsNone(result["parsed"], item["text"])
                continue
            text, server_text = next(s for s in SHARED if s[0] == item["text"])
            expected = core.parse_qr(server_text)
            self.assertEqual(result["parsed"], expected, text)
            recognised += expected is not None
        # The vectors must exercise both outcomes; a pair of parsers that
        # refuse everything would agree just as quietly.
        self.assertGreaterEqual(recognised, 10)

    def test_every_kind_has_a_builder_the_server_reads_back(self):
        items = []
        for build, arg, _, _ in BUILT:
            items += [{"build": build, "arg": arg, "web": True, "path": path} for path in ("/", "/powwow/index.html")]
            items.append({"build": build, "arg": arg, "web": False})
        results = run_grammar(items)
        index = 0
        for build, arg, kind, page in BUILT:
            raw = core.qr_payload(kind, arg)
            for path in ("/", "/powwow/index.html"):
                result = results[index]
                index += 1
                self.assertEqual(result["built"], "https://powwow.sami{}#{}?s={}".format(path, "/" + page, raw), (build, arg))
                self.assertEqual(result["parsed"], core.parse_qr(raw), (build, arg))
            result = results[index]
            index += 1
            # Off the web (a saved page, a kiosk) there is no origin to link to.
            self.assertEqual(result["built"], raw, (build, arg))
            self.assertEqual(result["parsed"], core.parse_qr(raw), (build, arg))


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def captured(source, pattern, what):
    """The first match, or a test failure that names what was not found."""
    found = re.search(pattern, source, re.S)
    if not found:
        raise AssertionError("could not find {} in the source".format(what))
    return found


def exports(module_file):
    return set(re.findall(r"export\s+(?:async\s+)?function\s+(\w+)\(", read(module_file)))


ROUTE_LINE = re.compile(
    r"^\s{2}(\w+): \{ title: (?:'[^']*'|\"[^\"]*\"|`[^`]*`), tab: (?:'(\w+)'|null)"
    r"(?:, staff: true)?, render: (\w+)\.(\w+)(?:, mount: (\w+)\.(\w+))? \},?$",
    re.M,
)
MODULES = {"pub": "powwow/static/js/public.js", "staff": "powwow/static/js/staff.js"}


def shell_routes():
    """The ROUTES table of app.js: (name, tab, module, render, mount) per line."""
    source = read("powwow/static/js/app.js")
    routes = ROUTE_LINE.findall(source)
    # The whole table is matched, not a convenient part of it.
    declared = len(re.findall(r"^\s{2}\w+: \{ title:", source, re.M))
    return routes, declared


def tab_bar():
    """The TABS table of app.js: (key, label) per tab."""
    block = captured(read("powwow/static/js/app.js"), r"const TABS = \[(.*?)\];", "the tab bar").group(1)
    return re.findall(r"\['(\w+)', '([^']+)'\]", block)


class TestShellWiring(unittest.TestCase):
    def test_every_tab_is_a_route_and_every_route_view_exists(self):
        routes, declared = shell_routes()
        self.assertEqual(len(routes), declared)
        tabs = tab_bar()
        tab_keys = [key for key, _ in tabs]
        self.assertEqual(len(tab_keys), len(set(tab_keys)), "a tab is listed twice")
        by_name = {}
        for name, tab, module, render, mount_module, mount in routes:
            self.assertEqual(mount_module or module, module, "route {} mounts from another module".format(name))
            by_name[name] = {"tab": tab, "module": module, "render": render, "mount": mount}
        for key, _label in tabs:
            self.assertIn(key, by_name, "tab {} has no route".format(key))
            self.assertEqual(by_name[key]["tab"], key, "tab {} opens a page filed under another tab".format(key))
        for name, route in by_name.items():
            self.assertIn(route["tab"], tab_keys, "route {} is filed under tab {!r}".format(name, route["tab"]))
            exported = exports(MODULES[route["module"]])
            self.assertIn(route["render"], exported, "{}.{}".format(route["module"], route["render"]))
            if route["mount"]:
                self.assertIn(route["mount"], exported, "{}.{}".format(route["module"], route["mount"]))

    def test_staff_navigation_names_staff_routes(self):
        block = captured(read("powwow/static/js/staff.js"), r"const NAV = \[(.*?)\];", "the staff navigation").group(1)
        entries = re.findall(r"\['(\w+)', '([^']+)'\]", block)
        routes, _ = shell_routes()
        staff_routes = {name for (name, tab, *_rest) in routes if tab == "staffcheckin"}
        for name, _label in entries:
            self.assertIn(name, staff_routes, "staff navigation points at {}".format(name))
        # Every staff page is one tap from the bar, or one link away from a page that is.
        source = read("powwow/static/js/staff.js")
        for name in staff_routes - {"stafflogin"}:
            reachable = name in {n for n, _label in entries} or re.search(r"#/" + name + r"[/\"'`$]", source)
            self.assertTrue(reachable, "staff page {} is unreachable".format(name))


def audited_actions(source):
    """Action names the API writes to the audit table, dynamic ones expanded."""
    # A literal ends in a letter: "vendor." + action is a dynamic name.
    actions = set(re.findall(r'\.audit\(\s*conn,\s*[^,]+,\s*"([a-z_][a-z_.]*[a-z_])"', source))
    for m in re.finditer(r'\.audit\(\s*conn,\s*"staff",\s*"([a-z]+)\." \+ action', source):
        handler = source[source.rfind("\n    def ", 0, m.start()):]
        block = captured(handler, r"allowed = \{(.*?)\}", "the allowed-actions table of a status handler").group(1)
        for action in re.findall(r'"(\w+)":\s*\(', block):
            actions.add("{}.{}".format(m.group(1), action))
    return actions


class TestActivityLogAndTemplates(unittest.TestCase):
    def test_every_audited_action_has_a_label_on_screen(self):
        block = captured(read("powwow/static/js/ui.js"), r"export const AUDIT_LABEL = \{(.*?)\n\};", "AUDIT_LABEL").group(1)
        labels = set(re.findall(r"'?([a-z_.]+)'?: '", block))
        audited = audited_actions(read("powwow/api.py"))
        self.assertGreaterEqual(len(audited), 25)
        self.assertEqual(audited - labels, set(), "audited but shown as a raw code")

    def test_no_inline_style_or_handler_is_emitted(self):
        files = sorted((STATIC / "js").glob("*.js")) + [STATIC / "index.html"]
        self.assertGreaterEqual(len(files), 7)
        for path in files:
            source = path.read_text(encoding="utf-8")
            for pattern in (r'style="', r'[\s"\'`]on[a-z]+="', r"javascript:"):
                self.assertIsNone(re.search(pattern, source), "{} matches in {}".format(pattern, path.name))


def core_names(name):
    """The strings in a tuple constant of core.py, such as VENDOR_TYPES."""
    block = re.search(r"^{} = \((.*?)\)$".format(name), read("powwow/core.py"), re.M | re.S)
    if not block:
        raise AssertionError("could not find {} in core.py".format(name))
    return set(re.findall(r'"([a-z_]+)"', block.group(1)))


def ui_map(name):
    """The keys of an object constant exported by ui.js."""
    block = captured(read("powwow/static/js/ui.js"), r"export const {} = \{{(.*?)\n\}};".format(name), name + " in ui.js").group(1)
    return set(re.findall(r"^\s*'?([a-z_]+)'?:", block, re.M))


class TestVendorScreens(unittest.TestCase):
    def test_vendors_have_a_public_tab_and_page(self):
        routes, _declared = shell_routes()
        self.assertIn(("vendors", "Vendors"), tab_bar())
        self.assertIn(("vendors", "vendors", "pub", "renderVendors", "pub", "mountVendors"), routes)

    def test_staff_have_a_vendor_list_and_a_record_page(self):
        routes, _declared = shell_routes()
        staff_routes = {name for (name, tab, *_rest) in routes if tab == "staffcheckin"}
        self.assertLessEqual({"staffvendors", "staffvendor"}, staff_routes)
        block = captured(read("powwow/static/js/staff.js"), r"const NAV = \[(.*?)\];", "the staff navigation").group(1)
        self.assertIn("staffvendors", {name for name, _label in re.findall(r"\['(\w+)', '([^']+)'\]", block)})
        # The two phone-width fixes, pinned: the vendor status tabs sit four
        # across instead of scrolling out of sight, and the pass code on the
        # record page stays on one line beside its QR box.
        self.assertIn('<div class="tabs four" role="tablist" aria-label="Vendor status">', read("powwow/static/js/staff.js"))
        css = read("powwow/static/app.css")
        self.assertIn(".tabs.four { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));", css)
        self.assertIn(".card .big-number.mono { font-size: 1.75rem; white-space: nowrap; }", css)

    def test_every_vendor_status_and_type_has_a_label(self):
        for name in ("VENDOR_STATUS", "VENDOR_TYPES", "CAMP_STATUS"):
            self.assertLessEqual(core_names(name), ui_map(name), name)


class TestDrumGroupScreens(unittest.TestCase):
    def test_drum_groups_have_a_public_tab_and_page(self):
        routes, _declared = shell_routes()
        self.assertIn(("drums", "Drums"), tab_bar())
        self.assertIn(("drums", "drums", "pub", "renderDrums", "pub", "mountDrums"), routes)

    def test_staff_have_a_drum_list_and_a_record_page(self):
        routes, _declared = shell_routes()
        staff_routes = {name for (name, tab, *_rest) in routes if tab == "staffcheckin"}
        self.assertLessEqual({"staffdrums", "staffdrum"}, staff_routes)
        block = captured(read("powwow/static/js/staff.js"), r"const NAV = \[(.*?)\];", "the staff navigation").group(1)
        self.assertIn("staffdrums", {name for name, _label in re.findall(r"\['(\w+)', '([^']+)'\]", block)})
        # The desk's session picker and points ledger are on the record page.
        source = read("powwow/static/js/staff.js")
        self.assertIn("data-form=\"drum-checkin-form\"", source)
        self.assertIn("<h2>Drum groups</h2>", source)  # the staff points view lists them

    def test_every_drum_group_status_has_a_label(self):
        self.assertLessEqual(core_names("DRUM_GROUP_STATUS"), ui_map("DRUM_GROUP_STATUS"))
