"""The payment methods API: what staff may change, who may change it, and what
a payer is told. A real App over a real database; no socket needed.

Powwow Hub has one event and no organizations, so the Conference Hub's org
owner/admin check becomes this app's staff gate: the same staff PIN session that
every other /api/staff/ route needs, enforced by the router and again by the
handler. A standalone event with no methods answers an empty list.
"""
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import PIN, SETUP_KEY, call, make_app  # noqa: E402
from payment_vectors import (  # noqa: E402
    BTC_SEGWIT, EVM_RECIPIENT, MAZA,
)

from powwow import core, payments  # noqa: E402

PEER = "203.0.113.9"


class PaymentCase(unittest.TestCase):
    """One event, set up, with a staff session."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app, self.clock = make_app(self.tmp.name)
        self.addCleanup(self.app.db.close)
        patcher = mock.patch.object(core, "PIN_ITERATIONS", 1000)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.token = None
        self.setup_event()

    def setup_event(self):
        status, data, _ = call(self.app, "POST", "/api/setup", {
            "setup_key": SETUP_KEY, "name": "Eagle Creek Pow Wow", "location": "Fairgrounds",
            "start_date": "2026-08-14", "end_date": "2026-08-16",
            "tz": "America/Denver", "pin": PIN,
        }, peer="127.0.0.1")
        self.assertEqual(status, 201, data)
        status, data, _ = call(self.app, "POST", "/api/staff/session", {"pin": PIN}, peer="198.51.100.7")
        self.assertEqual(status, 200, data)
        self.token = data["token"]
        return self.token

    # -- calls -------------------------------------------------------------- #

    def save(self, body, token=None):
        return call(self.app, "POST", "/api/staff/payment-methods", body, token=token or self.token)

    def listed(self, token=None):
        status, data, _ = call(self.app, "GET", "/api/staff/payment-methods", token=token or self.token)
        self.assertEqual(status, 200, data)
        return data

    def public(self):
        status, data, _ = call(self.app, "GET", "/api/payment-methods")
        self.assertEqual(status, 200, data)
        return data

    def remove(self, method, token=None):
        return call(self.app, "DELETE", "/api/staff/payment-methods/{}".format(method),
                    token=token or self.token)


class TestTheStaffSide(PaymentCase):
    def test_staff_adds_lists_and_removes_a_method(self):
        status, data, _ = self.save({"method": "mazacoin", "handle": MAZA, "label": "Dues", "amount": "25"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["payment_method"],
                         {"method": "mazacoin", "label": "Dues", "handle": MAZA, "amount": "25", "enabled": True})
        self.assertEqual(self.listed(), [data["payment_method"]])

        status, data, _ = self.remove("mazacoin")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["payment_methods"], [])
        self.assertEqual(self.listed(), [])

    def test_every_method_can_be_saved(self):
        handles = {"mazacoin": MAZA, "maza_s": EVM_RECIPIENT, "usdc": EVM_RECIPIENT,
                   "bitcoin": BTC_SEGWIT, "paypal": "trihealth", "cashapp": "$TriHealth",
                   "venmo": "Tri-Health"}
        for method, handle in handles.items():
            body = {"method": method, "handle": handle}
            if method in ("usdc",):
                body["amount"] = "1.5"   # an ERC-20 transfer needs an amount
            status, data, _ = self.save(body)
            self.assertEqual(status, 200, (method, data))
        self.assertEqual([m["method"] for m in self.listed()], list(payments.PAYMENT_METHODS))

    def test_the_list_is_in_the_one_order(self):
        for method, handle in (("venmo", "Tri-Health"), ("mazacoin", MAZA), ("paypal", "trihealth")):
            self.save({"method": method, "handle": handle})
        self.assertEqual([m["method"] for m in self.listed()], ["mazacoin", "paypal", "venmo"])

    def test_saving_the_same_method_twice_replaces_it(self):
        self.save({"method": "paypal", "handle": "trihealth", "amount": "25"})
        status, data, _ = self.save({"method": "paypal", "handle": "trihealth2", "amount": "40"})
        self.assertEqual(status, 200, data)
        listed = self.listed()
        self.assertEqual(len(listed), 1)
        self.assertEqual((listed[0]["handle"], listed[0]["amount"]), ("trihealth2", "40"))

    def test_a_method_can_be_saved_disabled(self):
        status, data, _ = self.save({"method": "venmo", "handle": "Tri-Health", "enabled": False})
        self.assertEqual(status, 200, data)
        self.assertFalse(data["payment_method"]["enabled"])
        self.assertEqual(self.public(), [])

    def test_enabled_must_be_true_or_false(self):
        status, data, _ = self.save({"method": "venmo", "handle": "Tri-Health", "enabled": "yes"})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "invalid")

    def test_a_bad_handle_is_refused_and_nothing_is_stored(self):
        status, data, _ = self.save({"method": "bitcoin", "handle": "not an address"})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "bad_handle")
        self.assertEqual(self.listed(), [])

    def test_a_checksum_that_does_not_hold_is_refused(self):
        # One character of a real-looking address changed: the checksum fails.
        broken = BTC_SEGWIT[:-1] + ("q" if BTC_SEGWIT[-1] != "q" else "p")
        status, data, _ = self.save({"method": "bitcoin", "handle": broken})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "bad_handle")
        self.assertEqual(self.listed(), [])

    def test_a_bad_method_is_refused(self):
        status, data, _ = self.save({"method": "dogecoin", "handle": "DAddr"})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "bad_method")

    def test_a_bad_amount_is_refused(self):
        status, data, _ = self.save({"method": "paypal", "handle": "trihealth", "amount": "twenty"})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "bad_amount")

    def test_a_label_too_long_is_refused(self):
        status, data, _ = self.save({"method": "paypal", "handle": "trihealth", "label": "x" * 81})
        self.assertEqual(status, 400, data)

    def test_removing_a_method_that_is_not_there_is_a_404(self):
        status, data, _ = self.remove("venmo")
        self.assertEqual(status, 404, data)
        status, data, _ = self.remove("dogecoin")
        self.assertEqual(status, 404, data)

    def test_a_change_is_on_the_audit_log(self):
        self.save({"method": "mazacoin", "handle": MAZA, "amount": "25"})
        self.save({"method": "mazacoin", "handle": MAZA, "amount": "30"})
        self.remove("mazacoin")
        rows = self.app.db.all("SELECT actor, action, detail FROM audit ORDER BY id")
        self.assertEqual([(r["actor"], r["action"]) for r in rows if r["action"].startswith("payment_method")],
                         [("staff", "payment_method.add"),
                          ("staff", "payment_method.update"),
                          ("staff", "payment_method.delete")])
        self.assertEqual(rows[-1]["detail"], "mazacoin")


class TestTheStaffGate(PaymentCase):
    """The same gate every /api/staff/ route uses: a staff PIN session."""

    def test_no_session_is_refused_on_every_route(self):
        for method, path, body in (("GET", "/api/staff/payment-methods", None),
                                   ("POST", "/api/staff/payment-methods",
                                    {"method": "paypal", "handle": "trihealth"}),
                                   ("DELETE", "/api/staff/payment-methods/paypal", None)):
            status, data, _ = call(self.app, method, path, body)
            self.assertEqual(status, 401, (method, path, data))
            self.assertEqual(data["error"]["code"], "unauthorized")

    def test_a_made_up_token_is_refused(self):
        status, data, _ = call(self.app, "GET", "/api/staff/payment-methods", token="not-a-session")
        self.assertEqual(status, 401, data)
        self.assertEqual(self.public(), [])

    def test_a_signed_out_session_is_refused(self):
        status, data, _ = call(self.app, "DELETE", "/api/staff/session", token=self.token)
        self.assertEqual(status, 200, data)
        status, data, _ = self.save({"method": "paypal", "handle": "trihealth"})
        self.assertEqual(status, 401, data)
        self.assertEqual(self.public(), [])

    def test_the_public_list_needs_no_session(self):
        self.save({"method": "cashapp", "handle": "$TriHealth", "amount": "25"})
        status, data, _ = call(self.app, "GET", "/api/payment-methods")
        self.assertEqual(status, 200, data)
        self.assertEqual(data[0]["payload"], "https://cash.app/$TriHealth/25")


class TestMazaSIsANativeTransfer(PaymentCase):
    """MAZA-S is a native Avalanche C-Chain transfer to the event's own address.
    There is no token contract, so nothing has to be configured before a method
    is saved or drawn; a malformed 0x address is refused like any other handle."""

    def test_it_saves_with_no_configuration_at_all(self):
        status, data, _ = self.save({"method": "maza_s", "handle": EVM_RECIPIENT, "amount": "1.5"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["payment_method"]["method"], "maza_s")
        self.assertEqual(self.public(), [{
            "method": "maza_s", "label": "", "handle": EVM_RECIPIENT,
            "payload": "ethereum:{}@43114?value=1500000000000000000".format(EVM_RECIPIENT),
        }])

    def test_the_payload_names_the_recipient_and_the_chain_not_a_contract(self):
        self.save({"method": "maza_s", "handle": EVM_RECIPIENT})
        payload = self.public()[0]["payload"]
        self.assertEqual(payload, "ethereum:{}@43114".format(EVM_RECIPIENT))
        self.assertNotIn("/transfer", payload)
        self.assertNotIn("uint256", payload)

    def test_a_malformed_address_is_refused_and_nothing_is_stored(self):
        for bad in ("not-an-address", "0x" + "a" * 39, "0x" + "g" * 40, EVM_RECIPIENT[2:]):
            status, data, _ = self.save({"method": "maza_s", "handle": bad})
            self.assertEqual(status, 400, (bad, data))
            self.assertEqual(data["error"]["code"], "bad_handle")
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.public(), [])

    def test_the_app_has_no_maza_s_contract_path(self):
        self.assertFalse(hasattr(payments, "maza_s_token"))
        for code in ("maza_s_unconfigured", "maza_s_bad_contract", "POWWOW_MAZA_S_CONTRACT"):
            self.assertNotIn(code, pathlib.Path(payments.__file__).read_text(encoding="utf-8"))


class TestThePublicSide(PaymentCase):
    def test_an_event_with_no_methods_offers_nothing(self):
        self.assertEqual(self.public(), [])

    def test_an_event_that_is_not_set_up_yet_offers_nothing(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        app, _clock = make_app(other.name)
        self.addCleanup(app.db.close)
        status, data, _ = call(app, "GET", "/api/payment-methods")
        self.assertEqual(status, 200, data)
        self.assertEqual(data, [])

    def test_the_payloads_are_the_exact_strings(self):
        self.save({"method": "mazacoin", "handle": MAZA, "amount": "25", "label": "Dues 2026"})
        self.save({"method": "maza_s", "handle": EVM_RECIPIENT, "amount": "1.5"})
        self.save({"method": "paypal", "handle": "trihealth", "amount": "40"})
        self.assertEqual(self.public(), [
            {"method": "mazacoin", "label": "Dues 2026", "handle": MAZA,
             "payload": "maza:{}?amount=25&label=Dues%202026".format(MAZA)},
            {"method": "maza_s", "label": "", "handle": EVM_RECIPIENT,
             "payload": "ethereum:{}@43114?value=1500000000000000000".format(EVM_RECIPIENT)},
            {"method": "paypal", "label": "", "handle": "trihealth",
             "payload": "https://paypal.me/trihealth/40USD"},
        ])

    def test_a_disabled_method_is_not_leaked(self):
        self.save({"method": "paypal", "handle": "trihealth"})
        self.save({"method": "venmo", "handle": "Tri-Health", "enabled": False})
        listed = self.public()
        self.assertEqual([m["method"] for m in listed], ["paypal"])
        self.assertNotIn("Tri-Health", json.dumps(listed))

    def test_the_public_endpoint_needs_no_sign_in(self):
        self.save({"method": "cashapp", "handle": "$TriHealth", "amount": "25"})
        status, data, _ = call(self.app, "GET", "/api/payment-methods")
        self.assertEqual(status, 200, data)
        self.assertEqual(data[0]["payload"], "https://cash.app/$TriHealth/25")

    def test_a_removed_method_leaves_the_public_list(self):
        self.save({"method": "bitcoin", "handle": BTC_SEGWIT})
        self.assertEqual([m["method"] for m in self.public()], ["bitcoin"])
        self.remove("bitcoin")
        self.assertEqual(self.public(), [])


class TestTheTable(PaymentCase):
    """The table an existing database gains without losing a row."""

    def test_the_table_is_created_on_an_existing_database(self):
        # A database written before payment_methods existed: every other table
        # has rows, and opening it again adds the new table only.
        path = pathlib.Path(self.tmp.name) / "powwow.sqlite3"
        self.app.db.close()
        conn = self.app.db.connect()
        conn.execute("DROP TABLE payment_methods")
        conn.execute("PRAGMA user_version = 0")
        self.app.db.close()
        from powwow.db import Database
        again = Database(str(path))
        self.addCleanup(again.close)
        names = {r["name"] for r in again.all("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("payment_methods", names)
        self.assertEqual(again.list_payment_methods(), [])
        # The event set up before the table existed is still there.
        self.assertIsNotNone(again.one("SELECT name FROM event WHERE id = 1"))

    def test_one_row_per_method(self):
        self.save({"method": "paypal", "handle": "trihealth"})
        with self.assertRaises(Exception):
            with self.app.db.write() as conn:
                conn.execute("INSERT INTO payment_methods (method, handle, created_at, updated_at) "
                             "VALUES ('paypal', 'second', 'now', 'now')")


if __name__ == "__main__":
    unittest.main()
