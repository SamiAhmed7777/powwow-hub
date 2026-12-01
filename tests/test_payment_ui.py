"""The ways to pay in the browser: the wiring that ships, checked without a
browser, in the same spirit as test_frontend.py.

What matters here is that the page never writes a payment address of its own —
the server builds every payload and the page only carries it — that the picker
reaches the three registration flows, that the code is drawn by the app's own
encoder from the box's data-qr attribute, and that every payload the server
produces is small enough for the encoder to turn into a symbol.
"""
import inspect
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import PIN, ROOT, SETUP_KEY, call, make_app  # noqa: E402
from payment_vectors import BTC_SEGWIT, EVM_RECIPIENT, MAZA  # noqa: E402

from powwow import core, payments  # noqa: E402
from powwow.db import Database  # noqa: E402

STATIC = ROOT / "powwow" / "static"
NODE = shutil.which("node")


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def exported(name, source):
    """True when a module exports this function (the shell's route table
    names exports, so a route can only point at one that exists)."""
    return re.search(r"export\s+(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", source) is not None


class TestTheShellWiring(unittest.TestCase):
    def test_the_staff_page_is_a_route_a_tab_and_a_nav_entry(self):
        app = read("powwow/static/js/app.js")
        line = re.search(
            r"^  staffpayments: \{ title: '[^']*', tab: '(\w+)', staff: true, "
            r"render: staff\.(\w+), mount: staff\.(\w+) \},$", app, re.M)
        self.assertIsNotNone(line, "the payment page is not in the route table")
        tab, render, mount = line.groups()
        self.assertIn("['{}'".format(tab), app, "the route is filed under a tab that does not exist")
        staff = read("powwow/static/js/staff.js")
        self.assertTrue(exported(render, staff), render)
        self.assertTrue(exported(mount, staff), mount)
        nav = re.search(r"const NAV = \[(.*?)\];", staff, re.S).group(1)
        self.assertIn("['staffpayments'", nav, "the staff page is not one tap from the staff bar")

    def test_the_picker_and_its_mount_are_exported(self):
        pub = read("powwow/static/js/public.js")
        self.assertTrue(exported("paySection", pub))
        self.assertTrue(exported("mountPay", pub))


class TestThePicker(unittest.TestCase):
    """The page carries the payload the server built; it never makes one up."""

    def setUp(self):
        self.pub = read("powwow/static/js/public.js")

    def test_the_code_is_carried_in_a_data_qr_attribute(self):
        # The box the app's encoder fills is the same one every pass uses.
        self.assertIn('data-qr="${esc(first.payload)}"', self.pub)
        self.assertIn("data-pay-qr", self.pub)

    def test_choosing_a_method_rewrites_the_attribute_and_redraws(self):
        self.assertIn("box.setAttribute('data-qr', chosen.dataset.payPayload)", self.pub)
        self.assertIn("mountQr(box)", self.pub)

    def test_every_method_button_carries_the_servers_payload(self):
        self.assertIn('data-pay-payload="${esc(m.payload)}"', self.pub)
        self.assertIn('aria-pressed="${index === 0 ? ', self.pub)

    @staticmethod
    def block_of(source, name):
        """One exported function's text, from its declaration to the next export."""
        for prefix in ("export async function ", "export function "):
            start = source.find(prefix + name + "(")
            if start != -1:
                end = source.find("\nexport ", start + 1)
                return source[start:end if end != -1 else len(source)]
        raise AssertionError("no exported function {}".format(name))

    def test_the_three_registration_flows_offer_it(self):
        # Dancer, campsite and vendor: the registration form and the pass that
        # follows it each carry the picker.
        for name in ("renderRegister", "renderPass", "renderCamp", "renderVendors"):
            self.assertIn("paySection(ctx)", self.block_of(self.pub, name), name)
        for name in ("mountRegister", "mountPass", "mountCamp", "mountVendors"):
            self.assertIn("mountPay(root, ctx.signal)", self.block_of(self.pub, name), name)

    def test_nothing_at_all_when_the_event_offers_no_methods(self):
        self.assertIn("if (!Array.isArray(methods) || !methods.length) return '';", self.pub)

    def test_the_picker_reads_the_public_route(self):
        self.assertIn("api('GET', '/payment-methods')", self.pub)


class TestTheStaffForm(unittest.TestCase):
    def setUp(self):
        self.staff = read("powwow/static/js/staff.js")

    def test_the_form_posts_to_the_staff_route(self):
        self.assertIn("api('POST', '/staff/payment-methods'", self.staff)
        self.assertIn("api('DELETE', '/staff/payment-methods/' + encodeURIComponent(method)", self.staff)
        self.assertIn("api('GET', '/staff/payment-methods'", self.staff)

    def test_the_form_asks_for_every_column_the_table_holds(self):
        for name in ('name="method"', 'name="handle"', 'name="label"', 'name="amount"', 'name="enabled"'):
            self.assertIn(name, self.staff, name)

    def test_every_value_is_written_with_textcontent_not_markup(self):
        # The list is built with esc() around stored values; a handle is a value
        # an organizer typed, so it is never pasted into the page as markup.
        self.assertIn("${esc(m.handle)}", self.staff)
        self.assertIn("${esc(paymentName(m.method))}", self.staff)


class TestTheLabels(unittest.TestCase):
    def test_the_page_and_the_module_name_the_methods_the_same(self):
        block = re.search(r"export const PAYMENT_METHODS = \[(.*?)\n\];",
                          read("powwow/static/js/ui.js"), re.S).group(1)
        pairs = re.findall(r"\['(\w+)', '([^']+)'\]", block)
        self.assertEqual([key for key, _ in pairs], list(payments.PAYMENT_METHODS))
        self.assertEqual({key: label for key, label in pairs}, payments.PAYMENT_LABELS)

    def test_the_audit_log_names_each_change(self):
        block = re.search(r"export const AUDIT_LABEL = \{(.*?)\n\};",
                          read("powwow/static/js/ui.js"), re.S).group(1)
        for action in ("payment_method.add", "payment_method.update", "payment_method.delete"):
            self.assertIn("'{}'".format(action), block, action)


class TestNoAddressInTheSource(unittest.TestCase):
    """Destinations come from the event's rows or the deployment's environment,
    never from a line of code. payments.py is the one exception: it carries
    USDC's well-known native contract as a default, exactly as Conference Hub
    ships it."""

    FILES = ("powwow/api.py", "powwow/db.py", "powwow/static/js/app.js",
             "powwow/static/js/public.js", "powwow/static/js/staff.js",
             "powwow/static/js/ui.js", "powwow/static/js/qr.js")

    def test_no_evm_address_or_coin_address_is_written_into_the_app(self):
        for rel in self.FILES:
            source = read(rel)
            for pattern in (r"0x[0-9a-fA-F]{40}", r"\bbc1[0-9a-z]{20,}", r"\bmaza1[0-9a-z]{20,}"):
                self.assertIsNone(re.search(pattern, source), "{} in {}".format(pattern, rel))

    def test_no_contract_or_amount_default_is_written_into_the_app(self):
        self.assertEqual(inspect.signature(Database.set_payment_method).parameters["amount"].default, "")
        self.assertNotIn("CONFERENCE_", read("powwow/api.py") + read("powwow/db.py"))

    def test_maza_s_needs_no_contract_and_usdc_reads_this_apps_variables(self):
        source = read("powwow/payments.py")
        # MAZA-S is a native transfer: no contract, no decimals, no variable.
        self.assertNotIn("POWWOW_MAZA_S_CONTRACT", source)
        self.assertNotIn("MAZA_S_CONTRACT_ENV", source)
        self.assertNotIn("maza_s_token", source)
        # USDC keeps its ERC-20 contract, configured through this app's names.
        self.assertIn('USDC_CONTRACT_ENV = "POWWOW_USDC_CONTRACT"', source)
        self.assertIn('USDC_DECIMALS_ENV = "POWWOW_USDC_DECIMALS"', source)
        self.assertIn("os.environ.get(contract_env)", source)
        self.assertNotIn("POWWOW_MAZA_S_DECIMALS", source)


class TestTheEncoderCanDrawEveryPayload(unittest.TestCase):
    """The vendor encoder the page uses, run over the payloads the server
    builds for a real event: each has to fit a symbol."""

    SCRIPT = r"""
import fs from 'node:fs';
const { qrcode } = await import('./powwow/static/vendor/qrcode.mjs');
const out = [];
for (const payload of JSON.parse(fs.readFileSync(0, 'utf8'))) {
  const qr = qrcode(0, 'M');
  qr.addData(payload);
  qr.make();
  out.push({ modules: qr.getModuleCount(), dark: qr.isDark(0, 0) });
}
process.stdout.write(JSON.stringify(out));
"""

    def encode(self, payloads):
        if not NODE:
            raise unittest.SkipTest("node is not installed on this machine")
        done = subprocess.run([NODE, "--input-type=module", "-e", self.SCRIPT], cwd=str(ROOT),
                              input=json.dumps(payloads), capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return json.loads(done.stdout)

    def test_every_payload_the_event_offers_is_drawable(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app, _clock = make_app(tmp.name)
        self.addCleanup(app.db.close)
        with mock.patch.object(core, "PIN_ITERATIONS", 1000):
            status, data, _ = call(app, "POST", "/api/setup", {
                "setup_key": SETUP_KEY, "name": "Eagle Creek", "start_date": "2026-08-14",
                "end_date": "2026-08-15", "tz": "America/Denver", "pin": PIN}, peer="127.0.0.1")
            self.assertEqual(status, 201, data)
            status, data, _ = call(app, "POST", "/api/staff/session", {"pin": PIN}, peer="198.51.100.7")
            self.assertEqual(status, 200, data)
            token = data["token"]
            saved = [
                {"method": "mazacoin", "handle": MAZA, "amount": "25", "label": "Dues 2026"},
                {"method": "maza_s", "handle": EVM_RECIPIENT, "amount": "1.5"},
                {"method": "usdc", "handle": EVM_RECIPIENT, "amount": "12.50"},
                {"method": "bitcoin", "handle": BTC_SEGWIT, "amount": "0.05"},
                {"method": "paypal", "handle": "trihealth", "amount": "40"},
                {"method": "cashapp", "handle": "$TriHealth", "amount": "25"},
                {"method": "venmo", "handle": "Tri-Health", "amount": "12345678"},
            ]
            for body in saved:
                status, data, _ = call(app, "POST", "/api/staff/payment-methods", body, token=token)
                self.assertEqual(status, 200, (body, data))
        status, methods, _ = call(app, "GET", "/api/payment-methods")
        self.assertEqual(status, 200, methods)
        self.assertEqual(len(methods), len(saved))
        results = self.encode([m["payload"] for m in methods])
        for method, result in zip(methods, results):
            # 21x21 is the smallest symbol; anything under 90 is well within
            # what a phone camera reads, and a drawn symbol is not blank.
            self.assertGreaterEqual(result["modules"], 21, method)
            self.assertLessEqual(result["modules"], 90, method)


if __name__ == "__main__":
    unittest.main()
