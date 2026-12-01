"""The payment methods an organizer accepts, and the exact string a payment QR
code encodes.

This module is deliberately self-contained: it imports nothing from
``conference`` and nothing outside the standard library, so another project
(Powwow Hub) can copy the file verbatim and get the same payloads and the same
rules. ``docs/payment-qr-spec.md`` is the written form of what is here.

A payload is what a wallet or a payment app reads from a QR code, so it has to
be exactly what that app expects. A wrong scheme, a missing chain id, a
mis-encoded label or — worse — an address whose checksum does not hold makes a
code that scans and then pays the wrong place or nothing at all. So the handle
rules below decode the address the way the network does: Base58Check for the
legacy chains and Bech32/Bech32m for segwit, checksum and all. A value that
does not decode is refused, not passed through.
"""
# Copied from Conference Hub (conference/payments.py) with only the two USDC
# environment-variable names changed for this app: CONFERENCE_USDC_CONTRACT and
# CONFERENCE_USDC_DECIMALS are renamed POWWOW_USDC_CONTRACT and
# POWWOW_USDC_DECIMALS. Every other line is the original, unchanged.
from __future__ import annotations

import hashlib
import os
from typing import Any
from urllib.parse import quote

# The methods, in the order every list shows them. The key is what the database
# and the API carry; the label is what a person reads.
PAYMENT_METHODS = ("mazacoin", "maza_s", "usdc", "bitcoin", "paypal", "cashapp", "venmo")

PAYMENT_LABELS = {
    "mazacoin": "MazaCoin",
    "maza_s": "MAZA-S",
    "usdc": "USDC",
    "bitcoin": "Bitcoin",
    "paypal": "PayPal",
    "cashapp": "Cash App",
    "venmo": "Venmo",
}

# The longest label a payment method may carry (a note to the payer).
LABEL_MAX = 80

# Avalanche C-Chain: 43114 is mainnet, 43113 is Fuji (testnet). MAZA-S is a
# simple AVAX C-Chain address (an EIP-681 native transfer); USDC is an ERC-20
# token on the same chain (an EIP-681 ERC-20 transfer to the token contract).
MAZA_S_CHAIN_ID = 43114
MAZA_S_CHAIN_ID_FUJI = 43113

# USDC is a stablecoin with a well-known native contract on Avalanche C-Chain
# (6 decimals), so it works out of the box; an override lets a deployment point
# at a bridged USDC.e or another chain's contract.
USDC_CHAIN_ID = 43114
USDC_CONTRACT_DEFAULT = "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E"
USDC_CONTRACT_ENV = "POWWOW_USDC_CONTRACT"
USDC_DECIMALS_ENV = "POWWOW_USDC_DECIMALS"
USDC_DECIMALS_DEFAULT = 6

# Base58 (Bitcoin's and MazaCoin's alphabet): no 0, O, I or l, so a code read
# aloud is never mistyped into another one.
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX = {ch: i for i, ch in enumerate(_BASE58)}

# Bech32 (BIP173) and Bech32m (BIP350) share this alphabet.
_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_INDEX = {ch: i for i, ch in enumerate(_BECH32)}
_BECH32_CONST = 1
_BECH32M_CONST = 0x2BC830A3
_BECH32_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)

# Address version bytes, read from each chain's chainparams. MazaCoin is a
# Bitcoin 0.16 fork; its mainnet P2PKH/P2SH bytes are 50/9 and its segwit human
# readable part is "maza". Bitcoin is 0/5 with "bc".
_MAZA_P2PKH, _MAZA_P2SH = 50, 9
_BTC_P2PKH, _BTC_P2SH = 0, 5
_MAZA_HRP, _BTC_HRP = "maza", "bc"

_HEX = frozenset("0123456789abcdefABCDEF")


class ApiError(Exception):
    """A client-visible failure, shaped exactly like ``core.ApiError``.

    The class is repeated here rather than imported so this file stands alone;
    ``api.py`` turns one into the app's own error before it reaches a request.
    """

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self) -> dict:
        err = {"code": self.code, "message": self.message}
        err.update(self.extra)
        return {"error": err}


def is_method(method: Any) -> bool:
    return isinstance(method, str) and method in PAYMENT_METHODS


def label_for(method: str) -> str:
    """The name a person reads for a method; the key itself when unknown."""
    return PAYMENT_LABELS.get(method, str(method))


def validate_method(method: Any) -> str:
    """The method key, or a 400 naming the six that exist."""
    if not is_method(method):
        raise ApiError(400, "bad_method", "A payment method is one of: {}.".format(
            ", ".join(PAYMENT_METHODS)))
    return method


# --------------------------------------------------------------------------- #
# Base58Check: decode, then check the four-byte double-SHA256 checksum
# --------------------------------------------------------------------------- #

def _base58_decode(text: str) -> bytes:
    """The bytes a Base58 string stands for. Raises KeyError off the alphabet."""
    number = 0
    for char in text:
        number = number * 58 + _BASE58_INDEX[char]
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading = len(text) - len(text.lstrip("1"))
    return b"\x00" * leading + body


def _base58check_payload(text: str):
    """version byte + data when the checksum holds, else None."""
    try:
        raw = _base58_decode(text)
    except KeyError:
        return None
    if len(raw) < 5:
        return None
    payload, checksum = raw[:-4], raw[-4:]
    if hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] != checksum:
        return None
    return payload


# --------------------------------------------------------------------------- #
# Bech32 / Bech32m (BIP173 / BIP350): decode, check the checksum, the witness
# version and the program length
# --------------------------------------------------------------------------- #

def _bech32_polymod(values) -> int:
    chk = 1
    for value in values:
        top = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ value
        for i in range(5):
            chk ^= _BECH32_GEN[i] if ((top >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp: str) -> list:
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def _convertbits(data, frombits: int, tobits: int, pad: bool = True):
    """Regroup bits. With pad=False, rejects non-zero padding and more than the
    allowed four padding bits (BIP173 convertbits)."""
    acc = 0
    bits = 0
    out = []
    maxv = (1 << tobits) - 1
    max_acc = (1 << (frombits + tobits - 1)) - 1
    for value in data:
        if value < 0 or (value >> frombits):
            return None
        acc = ((acc << frombits) | value) & max_acc
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            out.append((acc >> bits) & maxv)
    if pad:
        if bits:
            out.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return out


def _bech32_ok(address: str, expected_hrp: str) -> bool:
    """True only for a segwit address on this hrp whose checksum, padding and
    witness program all hold."""
    if not 1 <= len(address) <= 90:
        return False
    if any(ord(c) < 33 or ord(c) > 126 for c in address):
        return False
    if address != address.lower() and address != address.upper():
        return False  # mixed case is never valid
    addr = address.lower()
    pos = addr.rfind("1")
    if pos < 1 or pos + 7 > len(addr):
        return False
    hrp = addr[:pos]
    if hrp != expected_hrp:
        return False
    try:
        data = [_BECH32_INDEX[c] for c in addr[pos + 1:]]
    except KeyError:
        return False
    const = _bech32_polymod(_bech32_hrp_expand(hrp) + data)
    if const not in (_BECH32_CONST, _BECH32M_CONST):
        return False
    witness_version = data[0]
    if witness_version > 16:
        return False  # only witness versions 0..16 exist (BIP173/BIP350)
    # Convert the 5-bit groups to the witness program BYTES, strictly: a valid
    # checksum can be built over an invalidly padded data part, so the padding
    # itself must be rejected (BIP173 convertbits with pad=False).
    program = _convertbits(data[1:-6], 5, 8, False)
    if program is None:
        return False
    if witness_version == 0:
        return len(program) in (20, 32) and const == _BECH32_CONST
    if not 2 <= len(program) <= 40:
        return False
    return const == _BECH32M_CONST


# --------------------------------------------------------------------------- #
# Handles: what the organizer typed, checked the way the network checks it
# --------------------------------------------------------------------------- #

def _text(handle: Any, said: str) -> str:
    if not isinstance(handle, str):
        raise ApiError(400, "bad_handle", said)
    value = handle.strip()
    if not value:
        raise ApiError(400, "bad_handle", said)
    return value


def _is_evm_address(value: str) -> bool:
    return (value.startswith("0x") and len(value) == 42
            and all(c in _HEX for c in value[2:]))


def _mazacoin(handle: str) -> str:
    said = ("A MazaCoin address is a base58check address starting with M (or a "
            "maza1... segwit address); its checksum must hold.")
    payload = _base58check_payload(handle)
    if payload is not None and len(payload) == 21 and payload[0] in (_MAZA_P2PKH, _MAZA_P2SH):
        return handle
    if _bech32_ok(handle, _MAZA_HRP):
        return handle
    raise ApiError(400, "bad_handle", said)


def _evm_address(handle: str, label: str) -> str:
    said = "A {} recipient is an Avalanche C-Chain address: 0x and 40 hexadecimal digits.".format(label)
    if len(handle) != 42 or handle[:2].lower() != "0x" or any(c not in _HEX for c in handle[2:]):
        raise ApiError(400, "bad_handle", said)
    return "0x" + handle[2:]  # normalise the prefix, keep the case (its checksum lives in it)


def _maza_s(handle: str) -> str:
    return _evm_address(handle, "MAZA-S")


def _usdc(handle: str) -> str:
    return _evm_address(handle, "USDC")


def _bitcoin(handle: str) -> str:
    said = ("A Bitcoin address is a base58check address (1.../3...) or a bc1... "
            "segwit address; its checksum must hold.")
    payload = _base58check_payload(handle)
    if payload is not None and len(payload) == 21 and payload[0] in (_BTC_P2PKH, _BTC_P2SH):
        return handle
    if _bech32_ok(handle, _BTC_HRP):
        return handle
    raise ApiError(400, "bad_handle", said)


def _paypal(handle: str) -> str:
    said = "A PayPal handle is 1 to 64 letters, digits, dots, dashes or underscores."
    if len(handle) > 64 or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
                               for ch in handle):
        raise ApiError(400, "bad_handle", said)
    return handle


def _cashapp(handle: str) -> str:
    said = "A Cash App handle (cashtag) is 1 to 32 letters and digits."
    value = handle[1:] if handle.startswith("$") else handle
    if not 1 <= len(value) <= 32 or not value.isascii() or not value.isalnum():
        raise ApiError(400, "bad_handle", said)
    return value


def _venmo(handle: str) -> str:
    said = "A Venmo handle is 1 to 64 letters, digits, dashes or underscores."
    if len(handle) > 64 or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                               for ch in handle):
        raise ApiError(400, "bad_handle", said)
    return handle


_HANDLE_RULES = {
    "mazacoin": _mazacoin,
    "maza_s": _maza_s,
    "usdc": _usdc,
    "bitcoin": _bitcoin,
    "paypal": _paypal,
    "cashapp": _cashapp,
    "venmo": _venmo,
}


def validate_handle(method: Any, handle: Any) -> str:
    """The handle in the form the payload uses, or a 400 saying what it is.

    Legacy addresses are decoded and their checksum checked; segwit addresses
    are decoded and their Bech32/Bech32m checksum, witness version and program
    length checked. Nothing here changes a case that carries meaning.
    """
    method = validate_method(method)
    value = _text(handle, "A {} handle is required.".format(label_for(method)))
    return _HANDLE_RULES[method](value)


# --------------------------------------------------------------------------- #
# Amounts
# --------------------------------------------------------------------------- #

_AMOUNT_DIGITS = frozenset("0123456789")


def validate_amount(amount: Any) -> str:
    """'' (no amount) or a plain decimal: digits, an optional point, at most
    eight places. Coin units for MazaCoin and Bitcoin, US dollars for PayPal,
    Cash App and Venmo; MAZA-S uses an 18-decimal native wei value and USDC uses
    its token decimals (both via ``_token_atomic``).

    A string is kept exactly as given (trailing zeros are the organizer's), so
    "1.50" stays "1.50" in the payload and in the code.
    """
    if amount is None:
        return ""
    if isinstance(amount, bool):
        raise ApiError(400, "bad_amount", "An amount is a number like 25 or 12.50.")
    if isinstance(amount, int):
        amount = str(amount)
    if not isinstance(amount, str):
        raise ApiError(400, "bad_amount", "An amount is a number like 25 or 12.50.")
    value = amount.strip()
    if not value:
        return ""
    if len(value) > 24:
        raise ApiError(400, "bad_amount", "An amount is a number like 25 or 12.50.")
    head, point, tail = value.partition(".")
    if not head or not head.isdigit() or set(head) - _AMOUNT_DIGITS:
        raise ApiError(400, "bad_amount", "An amount is a number like 25 or 12.50.")
    if point and (not tail or len(tail) > 8 or not tail.isdigit()):
        raise ApiError(400, "bad_amount", "An amount has at most eight decimal places.")
    return value


def _token_atomic(amount: Any, decimals: int, label: str = "MAZA-S") -> str:
    """A decimal token amount as the integer the transfer carries.

    "1.5" with 18 decimals -> "1500000000000000000". A token transfer needs an
    amount: an ERC-20 transfer with no value transfers zero tokens.
    """
    if isinstance(amount, int) and not isinstance(amount, bool):
        amount = str(amount)
    if not isinstance(amount, str):
        raise ApiError(400, "bad_amount", "A {} payment needs an amount like 25 or 1.5.".format(label))
    value = amount.strip()
    if not value:
        raise ApiError(400, "bad_amount", "A {} payment needs an amount like 25 or 1.5.".format(label))
    head, point, tail = value.partition(".")
    if not head or not head.isdigit() or (point and (not tail or not tail.isdigit())):
        raise ApiError(400, "bad_amount", "An amount is a number like 25 or 1.5.")
    if len(tail) > decimals:
        raise ApiError(400, "bad_amount",
                       "This token has at most {} decimal places.".format(decimals))
    return str(int(head + tail.ljust(decimals, "0")))


# --------------------------------------------------------------------------- #
# Token configuration (an ERC-20's contract and its decimals)
# --------------------------------------------------------------------------- #

def _token_config(contract_env: str, decimals_env: str, default_contract: str,
                  default_decimals: int, prefix: str, label: str) -> tuple:
    contract = (os.environ.get(contract_env) or default_contract or "").strip()
    if not contract:
        raise ApiError(400, prefix + "_unconfigured",
                       "{} needs its token contract set ({}).".format(label, contract_env))
    if not _is_evm_address(contract):
        raise ApiError(500, prefix + "_bad_contract",
                       "The configured {} contract is not a 0x address.".format(label))
    raw = (os.environ.get(decimals_env) or str(default_decimals)).strip()
    try:
        decimals = int(raw)
    except ValueError:
        raise ApiError(500, prefix + "_bad_decimals",
                       "The configured {} decimals is not a number.".format(label))
    if not 0 <= decimals <= 36:
        raise ApiError(500, prefix + "_bad_decimals",
                       "The configured {} decimals is out of range.".format(label))
    return contract, decimals


def usdc_token() -> tuple:
    """(contract, decimals) for USDC: the Avalanche native contract by default."""
    return _token_config(USDC_CONTRACT_ENV, USDC_DECIMALS_ENV, USDC_CONTRACT_DEFAULT,
                         USDC_DECIMALS_DEFAULT, "usdc", "USDC")


# --------------------------------------------------------------------------- #
# The payload
# --------------------------------------------------------------------------- #

def _query(params: list) -> str:
    """'?a=1&b=2' for the pairs that are set; '' when none is."""
    kept = [(name, value) for name, value in params if value]
    if not kept:
        return ""
    return "?" + "&".join("{}={}".format(name, quote(str(value), safe="")) for name, value in kept)


def payment_payload(method: str, handle: str, amount: str = "", label: str = "") -> str:
    """The exact string a payment QR code encodes for one method.

    The handle and the amount are validated here, so a code is never drawn from
    a value the wallet would refuse or, worse, read as something else.
    """
    method = validate_method(method)
    handle = validate_handle(method, handle)
    label = (label or "").strip() if isinstance(label, str) else ""
    if len(label) > LABEL_MAX:
        raise ApiError(400, "bad_label", "A label is {} characters or fewer.".format(LABEL_MAX))

    if method == "maza_s":
        # A simple AVAX C-Chain address: an EIP-681 native transfer to the
        # organization's 0x address on Avalanche C-Chain (chain 43114). This is
        # the simple address format chosen for MAZA-S; the wallet sends to the
        # address. An optional amount is the native value, in wei.
        tail = ""
        if isinstance(amount, str) and amount.strip():
            tail = "?value=" + _token_atomic(amount, 18, "MAZA-S")
        return "ethereum:{}@{}{}".format(handle, MAZA_S_CHAIN_ID, tail)

    if method == "usdc":
        # EIP-681 ERC-20 transfer to the native USDC contract: the contract is
        # the target and the transfer carries the recipient and the atomic amount.
        contract, decimals = usdc_token()
        atomic = _token_atomic(amount, decimals, "USDC")
        return "ethereum:{}@{}/transfer?address={}&uint256={}".format(
            contract, USDC_CHAIN_ID, handle, atomic)

    amount = validate_amount(amount)

    if method == "mazacoin":
        return "maza:{}{}".format(handle, _query([("amount", amount), ("label", label)]))
    if method == "bitcoin":
        return "bitcoin:{}{}".format(handle, _query([("amount", amount), ("label", label)]))
    if method == "paypal":
        return "https://paypal.me/{}{}".format(handle, "/{}USD".format(amount) if amount else "")
    if method == "cashapp":
        return "https://cash.app/${}{}".format(handle, "/{}".format(amount) if amount else "")
    if method == "venmo":
        # Venmo's pay link: the recipient, then the transaction kind and amount.
        tail = _query([("txn", "pay" if amount else ""), ("amount", amount)])
        return "https://venmo.com/u/{}{}".format(handle, tail)
    raise ApiError(400, "bad_method", "A payment method is one of: {}.".format(
        ", ".join(PAYMENT_METHODS)))  # unreachable: validate_method ran above


def method_row(row: Any) -> dict:
    """One stored method as the API and the page show it.

    ``row`` is any mapping with the column names (a sqlite3.Row included), so
    this file needs no database import. ``label`` is the organizer's own note
    ("Dues 2026"), not the method's name: the name comes from PAYMENT_LABELS,
    and the note is what the payer reads beside the code.
    """
    method = row["method"]
    return {
        "method": method,
        "label": row["label"] or "",
        "handle": row["handle"],
        "amount": row["amount"] or "",
        "enabled": bool(row["enabled"]),
    }
