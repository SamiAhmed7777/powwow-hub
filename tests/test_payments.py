import pathlib
import sys
import unittest

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from payment_vectors import (  # noqa: E402
    BODY20, BTC_P2PKH, BTC_P2SH, BTC_SEGWIT, BTC_TAPROOT, EVM_CONTRACT,
    EVM_RECIPIENT, MAZA, MAZA_P2SH, MAZA_SEGWIT, BECH32M_CONST, BECH32_CONST,
    UsdcEnv, convertbits, raw_bech32,
)

from powwow import payments  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / "powwow" / "payments.py"


class TestTheMethods(unittest.TestCase):
    def test_the_methods_are_in_one_order(self):
        self.assertEqual(payments.PAYMENT_METHODS,
                         ("mazacoin", "maza_s", "usdc", "bitcoin", "paypal", "cashapp", "venmo"))

    def test_each_method_has_the_label_a_person_reads(self):
        self.assertEqual(
            [payments.label_for(m) for m in payments.PAYMENT_METHODS],
            ["MazaCoin", "MAZA-S", "USDC", "Bitcoin", "PayPal", "Cash App", "Venmo"])

    def test_an_unknown_method_is_refused(self):
        for bad in ("dogecoin", "PayPal", "", None, 7):
            with self.assertRaises(payments.ApiError) as caught:
                payments.validate_method(bad)
            self.assertEqual(caught.exception.status, 400)
            self.assertEqual(caught.exception.code, "bad_method")

    def test_the_module_imports_nothing_from_the_app(self):
        # The whole point of the file: it stands alone, so another project can
        # copy it and get the same codes. It may not reach back into powwow.*.
        source = SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("from powwow", source)
        self.assertNotIn("import powwow", source)
        self.assertNotIn("from .", source)

    def test_the_environment_it_reads_is_this_apps(self):
        # The copy's only change from Conference Hub: the USDC variable names.
        self.assertEqual(payments.USDC_CONTRACT_ENV, "POWWOW_USDC_CONTRACT")
        self.assertEqual(payments.USDC_DECIMALS_ENV, "POWWOW_USDC_DECIMALS")
        for name in ("USDC_CONTRACT_ENV", "USDC_DECIMALS_ENV"):
            self.assertNotIn("CONFERENCE_", getattr(payments, name))

    def test_maza_s_has_no_token_configuration_at_all(self):
        # MAZA-S is a native transfer to the event's own address: no contract,
        # no decimals, no environment variable, no token helper.
        for name in ("MAZA_S_CONTRACT_ENV", "MAZA_S_DECIMALS_ENV",
                     "MAZA_S_CONTRACT_DEFAULT", "MAZA_S_DECIMALS_DEFAULT", "maza_s_token"):
            self.assertFalse(hasattr(payments, name), name)
        source = SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("POWWOW_MAZA_S_CONTRACT", source)
        self.assertNotIn("POWWOW_MAZA_S_DECIMALS", source)


class TestMazaCoinPayloads(unittest.TestCase):
    def test_a_bare_address(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA), "maza:" + MAZA)

    def test_a_p2sh_address(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA_P2SH), "maza:" + MAZA_P2SH)

    def test_a_segwit_address(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA_SEGWIT), "maza:" + MAZA_SEGWIT)

    def test_an_amount(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA, "25"), "maza:{}?amount=25".format(MAZA))

    def test_an_amount_and_a_label(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA, "25", "Dues 2026"),
                         "maza:{}?amount=25&label=Dues%202026".format(MAZA))

    def test_a_label_on_its_own(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA, "", "Registration"),
                         "maza:{}?label=Registration".format(MAZA))


class TestMazaSPayloads(unittest.TestCase):
    def test_it_is_an_avax_c_chain_address(self):
        # The method's code is the recipient on Avalanche C-Chain, chain 43114.
        self.assertEqual(payments.payment_payload("maza_s", EVM_RECIPIENT),
                         "ethereum:{}@43114".format(EVM_RECIPIENT))

    def test_it_needs_no_configuration(self):
        # A native transfer names the recipient and nothing else, so the same
        # code comes out with the USDC environment cleared.
        with UsdcEnv():
            self.assertEqual(payments.payment_payload("maza_s", EVM_RECIPIENT, "1.5"),
                             "ethereum:{}@43114?value=1500000000000000000".format(EVM_RECIPIENT))

    def test_an_amount_is_the_native_value_in_wei(self):
        self.assertEqual(payments.payment_payload("maza_s", EVM_RECIPIENT, "1.5"),
                         "ethereum:{}@43114?value=1500000000000000000".format(EVM_RECIPIENT))

    def test_too_many_places_for_the_native_value_is_refused(self):
        with self.assertRaises(payments.ApiError) as caught:
            payments.payment_payload("maza_s", EVM_RECIPIENT, "1." + "0" * 18 + "5")
        self.assertEqual(caught.exception.code, "bad_amount")

    def test_the_case_of_the_address_is_kept(self):
        mixed = "0x" + "aB" * 20
        self.assertEqual(payments.validate_handle("maza_s", mixed), mixed)

    def test_a_short_or_non_hex_address_is_refused(self):
        for bad in ("0x" + "a" * 39, "0x" + "a" * 41, "0x" + "g" * 40, EVM_RECIPIENT[2:], ""):
            with self.assertRaises(payments.ApiError) as caught:
                payments.validate_handle("maza_s", bad)
            self.assertEqual(caught.exception.code, "bad_handle")

    def test_a_mazacoin_address_is_not_a_maza_s_recipient(self):
        # The native model takes a C-Chain 0x address only: a MazaCoin address
        # (base58check, version 50) is refused, not passed through.
        for bad in (MAZA, MAZA_P2SH, MAZA_SEGWIT):
            with self.assertRaises(payments.ApiError) as caught:
                payments.payment_payload("maza_s", bad)
            self.assertEqual(caught.exception.code, "bad_handle")


class TestUsdcPayloads(unittest.TestCase):
    def test_it_is_an_eip681_erc20_transfer_to_the_native_contract(self):
        # USDC's contract is a deployment fact with a well-known default, so it
        # is the one address this module carries (as Conference Hub has it).
        self.assertEqual(
            payments.payment_payload("usdc", EVM_RECIPIENT, "12.50"),
            "ethereum:{}@43114/transfer?address={}&uint256=12500000".format(
                payments.USDC_CONTRACT_DEFAULT, EVM_RECIPIENT))

    def test_it_has_six_decimals(self):
        self.assertTrue(payments.payment_payload("usdc", EVM_RECIPIENT, "1").endswith("uint256=1000000"))

    def test_the_amount_is_required(self):
        with self.assertRaises(payments.ApiError) as caught:
            payments.payment_payload("usdc", EVM_RECIPIENT, "")
        self.assertEqual(caught.exception.code, "bad_amount")

    def test_a_non_address_recipient_is_refused(self):
        with self.assertRaises(payments.ApiError) as caught:
            payments.validate_handle("usdc", "not-an-address")
        self.assertEqual(caught.exception.code, "bad_handle")


class TestBitcoinPayloads(unittest.TestCase):
    def test_a_bech32_address(self):
        self.assertEqual(payments.payment_payload("bitcoin", BTC_SEGWIT), "bitcoin:" + BTC_SEGWIT)

    def test_a_taproot_address(self):
        self.assertEqual(payments.payment_payload("bitcoin", BTC_TAPROOT), "bitcoin:" + BTC_TAPROOT)

    def test_a_legacy_address(self):
        self.assertEqual(payments.payment_payload("bitcoin", BTC_P2PKH), "bitcoin:" + BTC_P2PKH)

    def test_a_p2sh_address(self):
        self.assertEqual(payments.payment_payload("bitcoin", BTC_P2SH), "bitcoin:" + BTC_P2SH)

    def test_an_amount_and_a_label(self):
        self.assertEqual(payments.payment_payload("bitcoin", BTC_SEGWIT, "0.05", "Pow wow dues"),
                         "bitcoin:{}?amount=0.05&label=Pow%20wow%20dues".format(BTC_SEGWIT))

    def test_a_label_on_its_own(self):
        self.assertEqual(payments.payment_payload("bitcoin", BTC_SEGWIT, "", "Dues"),
                         "bitcoin:{}?label=Dues".format(BTC_SEGWIT))


class TestPayPalPayloads(unittest.TestCase):
    def test_a_bare_handle(self):
        self.assertEqual(payments.payment_payload("paypal", "trihealth"), "https://paypal.me/trihealth")

    def test_an_amount_is_us_dollars(self):
        self.assertEqual(payments.payment_payload("paypal", "trihealth", "25"),
                         "https://paypal.me/trihealth/25USD")
        self.assertEqual(payments.payment_payload("paypal", "trihealth", "12.50"),
                         "https://paypal.me/trihealth/12.50USD")

    def test_a_label_is_not_part_of_the_link(self):
        self.assertEqual(payments.payment_payload("paypal", "trihealth", "", "Dues"),
                         "https://paypal.me/trihealth")


class TestCashAppPayloads(unittest.TestCase):
    def test_a_bare_cashtag(self):
        self.assertEqual(payments.payment_payload("cashapp", "TriHealth"), "https://cash.app/$TriHealth")

    def test_a_typed_dollar_sign_is_one_cashtag(self):
        self.assertEqual(payments.payment_payload("cashapp", "$TriHealth"), "https://cash.app/$TriHealth")
        self.assertEqual(payments.validate_handle("cashapp", "$TriHealth"), "TriHealth")

    def test_an_amount(self):
        self.assertEqual(payments.payment_payload("cashapp", "$TriHealth", "25"),
                         "https://cash.app/$TriHealth/25")


class TestVenmoPayloads(unittest.TestCase):
    def test_a_bare_handle(self):
        self.assertEqual(payments.payment_payload("venmo", "Tri-Health"), "https://venmo.com/u/Tri-Health")

    def test_an_amount_makes_a_pay_link(self):
        self.assertEqual(payments.payment_payload("venmo", "Tri-Health", "25"),
                         "https://venmo.com/u/Tri-Health?txn=pay&amount=25")

    def test_a_label_is_not_part_of_the_link(self):
        self.assertEqual(payments.payment_payload("venmo", "Tri-Health", "", "Dues"),
                         "https://venmo.com/u/Tri-Health")


class TestHandles(unittest.TestCase):
    def accepted(self, method, handle, expect=None):
        self.assertEqual(payments.validate_handle(method, handle),
                         expect if expect is not None else handle.strip())

    def refused(self, method, handle):
        with self.assertRaises(payments.ApiError) as caught:
            payments.validate_handle(method, handle)
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.code, "bad_handle")

    def test_mazacoin_checks_the_checksum_and_the_version(self):
        self.accepted("mazacoin", MAZA)
        self.accepted("mazacoin", MAZA_P2SH)
        self.accepted("mazacoin", MAZA_SEGWIT)
        self.accepted("mazacoin", "  " + MAZA + "  ")
        # one character changed breaks the checksum
        self.refused("mazacoin", MAZA[:-1] + ("1" if MAZA[-1] != "1" else "2"))
        # a Bitcoin address is a valid base58check string but the wrong version
        self.refused("mazacoin", BTC_P2PKH)
        self.refused("mazacoin", BTC_SEGWIT)          # right shape, wrong network
        self.refused("mazacoin", "M" + "0" * 30)      # 0 is not base58
        self.refused("mazacoin", "")
        self.refused("mazacoin", None)

    def test_bitcoin_checks_the_checksum(self):
        self.accepted("bitcoin", BTC_SEGWIT)
        self.accepted("bitcoin", BTC_TAPROOT)
        self.accepted("bitcoin", BTC_P2PKH)
        self.accepted("bitcoin", BTC_P2SH)
        self.refused("bitcoin", BTC_P2PKH[:-1] + ("1" if BTC_P2PKH[-1] != "1" else "2"))
        # the same address with one character of the data part changed: the
        # Bech32 checksum no longer holds
        tampered = BTC_SEGWIT[:-1] + ("q" if BTC_SEGWIT[-1] != "q" else "p")
        self.refused("bitcoin", tampered)
        self.refused("bitcoin", BTC_SEGWIT.upper()[:6] + BTC_SEGWIT[6:])   # mixed case
        self.refused("bitcoin", "bc1q ar0srrr7xfkvy5l643lydnw9re59")       # a space
        self.refused("bitcoin", MAZA)                                     # wrong network/version
        self.refused("bitcoin", "")
        self.refused("bitcoin", None)

    def test_a_whole_address_in_upper_case_is_still_valid(self):
        # BIP173 allows an all-upper address; the module lower-cases it to check.
        self.accepted("bitcoin", BTC_SEGWIT.upper(), BTC_SEGWIT.upper())

    def test_invalid_padding_is_refused(self):
        # A valid checksum can sit over an invalidly padded data part; the
        # padding itself must fail (convertbits with pad=False). A 20-byte
        # program is exactly 32 groups, so one extra group is five pad bits.
        data = [0] + convertbits(BODY20, 8, 5, True) + [1]
        self.refused("bitcoin", raw_bech32("bc", data, BECH32_CONST))

    def test_a_witness_version_above_16_is_refused(self):
        # Only witness versions 0..16 exist. Build a checksum-VALID v17 address
        # and prove it is still refused.
        data = [17] + [0] * 32
        self.refused("bitcoin", raw_bech32("bc", data, BECH32M_CONST))

    def test_paypal(self):
        self.accepted("paypal", "trihealth")
        self.accepted("paypal", "tri.health_2026-01")
        self.refused("paypal", "tri health")
        self.refused("paypal", "tri@health")
        self.refused("paypal", "t" * 65)
        self.refused("paypal", "")

    def test_cashapp(self):
        self.accepted("cashapp", "TriHealth", "TriHealth")
        self.accepted("cashapp", "$TriHealth", "TriHealth")
        self.refused("cashapp", "$")
        self.refused("cashapp", "Tri_Health")
        self.refused("cashapp", "T" * 33)
        self.refused("cashapp", "")

    def test_venmo(self):
        self.accepted("venmo", "Tri-Health_1")
        self.refused("venmo", "@Tri-Health")   # the @ is not part of the handle
        self.refused("venmo", "Tri Health")
        self.refused("venmo", "T" * 65)
        self.refused("venmo", "")

    def test_a_handle_is_text(self):
        for bad in (7, ["M"], {"handle": MAZA}):
            self.refused("mazacoin", bad)


class TestAmounts(unittest.TestCase):
    def test_absent_is_empty(self):
        for nothing in (None, "", "   "):
            self.assertEqual(payments.validate_amount(nothing), "")

    def test_whole_numbers_and_up_to_eight_places(self):
        for good in ("0", "25", "12.5", "12.50", "0.00000001", "1000000.12345678"):
            self.assertEqual(payments.validate_amount(good), good)

    def test_a_whole_number_sent_as_a_number_is_read(self):
        self.assertEqual(payments.validate_amount(25), "25")

    def test_anything_else_is_refused(self):
        for bad in ("-5", "+5", "1e5", ".5", "5.", "5,00", "abc", "12.123456789", "1 000", 1.5, True, ["25"]):
            with self.assertRaises(payments.ApiError) as caught:
                payments.validate_amount(bad)
            self.assertEqual(caught.exception.status, 400)
            self.assertEqual(caught.exception.code, "bad_amount")


class TestLabels(unittest.TestCase):
    def test_a_label_is_encoded_not_pasted(self):
        self.assertEqual(payments.payment_payload("mazacoin", MAZA, "", "Dues & fees"),
                         "maza:{}?label=Dues%20%26%20fees".format(MAZA))

    def test_a_label_longer_than_the_limit_is_refused(self):
        with self.assertRaises(payments.ApiError) as caught:
            payments.payment_payload("mazacoin", MAZA, "", "x" * (payments.LABEL_MAX + 1))
        self.assertEqual(caught.exception.code, "bad_label")


class TestTheUsdcTokenConfiguration(unittest.TestCase):
    """USDC's contract and decimals are deployment configuration, with the
    native Avalanche contract as the default; never a value in the source."""

    def test_the_native_contract_and_six_decimals_by_default(self):
        with UsdcEnv():
            self.assertEqual(payments.usdc_token(),
                             (payments.USDC_CONTRACT_DEFAULT, 6))

    def test_a_configured_contract_and_decimals(self):
        with UsdcEnv(contract=EVM_CONTRACT, decimals="6"):
            self.assertEqual(payments.usdc_token(), (EVM_CONTRACT, 6))

    def test_the_decimals_come_from_the_environment(self):
        with UsdcEnv(contract=EVM_CONTRACT, decimals="8"):
            self.assertEqual(payments.usdc_token(), (EVM_CONTRACT, 8))

    def test_a_contract_that_is_not_an_address_is_a_server_error(self):
        with UsdcEnv(contract="not-an-address"):
            with self.assertRaises(payments.ApiError) as caught:
                payments.usdc_token()
            self.assertEqual(caught.exception.status, 500)
            self.assertEqual(caught.exception.code, "usdc_bad_contract")

    def test_decimals_that_are_not_a_number_or_out_of_range_are_server_errors(self):
        for bad in ("six", "-1", "37"):
            with UsdcEnv(contract=EVM_CONTRACT, decimals=bad):
                with self.assertRaises(payments.ApiError) as caught:
                    payments.usdc_token()
                self.assertEqual(caught.exception.status, 500)
                self.assertEqual(caught.exception.code, "usdc_bad_decimals")

    def test_the_payload_follows_the_configured_contract(self):
        with UsdcEnv(contract=EVM_CONTRACT, decimals="6"):
            self.assertEqual(payments.payment_payload("usdc", EVM_RECIPIENT, "1.5"),
                             "ethereum:{}@43114/transfer?address={}&uint256=1500000".format(
                                 EVM_CONTRACT, EVM_RECIPIENT))


class TestMethodRow(unittest.TestCase):
    def test_a_stored_row_becomes_what_the_api_answers(self):
        row = {"method": "paypal", "label": "Dues", "handle": "trihealth", "amount": "25", "enabled": 1}
        self.assertEqual(payments.method_row(row),
                         {"method": "paypal", "label": "Dues", "handle": "trihealth", "amount": "25",
                          "enabled": True})

    def test_a_disabled_row_says_so(self):
        row = {"method": "venmo", "label": "", "handle": "Tri-Health", "amount": "", "enabled": 0}
        self.assertFalse(payments.method_row(row)["enabled"])


if __name__ == "__main__":
    unittest.main()
