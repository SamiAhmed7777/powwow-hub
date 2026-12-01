"""Addresses and environment for the payment tests, built at run time.

The payment module decodes every address the way its network does (Base58Check
for the legacy chains, Bech32/Bech32m for segwit), so a test fixture that pasted
an address in would only prove the module agrees with itself. Here the vectors
are *encoded* by this file's own Base58Check and Bech32/Bech32m encoders — the
other side of the module's decoders — from fixed bytes. Nothing in the suite
carries a real destination address, contract or amount.
"""
import hashlib
import os

# --------------------------------------------------------------------------- #
# Base58Check
# --------------------------------------------------------------------------- #

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def base58check(version: int, payload: bytes) -> str:
    """A version byte, the payload and the four-byte double-SHA256 checksum."""
    raw = bytes([version]) + payload
    digest = hashlib.sha256(hashlib.sha256(raw).digest()).digest()[:4]
    body = raw + digest
    number = int.from_bytes(body, "big")
    out = ""
    while number:
        number, remainder = divmod(number, 58)
        out = _B58[remainder] + out
    leading = len(body) - len(body.lstrip(b"\x00"))
    return "1" * leading + out


# --------------------------------------------------------------------------- #
# Bech32 / Bech32m (BIP173 / BIP350)
# --------------------------------------------------------------------------- #

_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
BECH32_CONST = 1
BECH32M_CONST = 0x2BC830A3


def _polymod(values) -> int:
    chk = 1
    for value in values:
        top = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ value
        for i in range(5):
            chk ^= _GEN[i] if ((top >> i) & 1) else 0
    return chk


def _hrp_expand(hrp: str):
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def checksum(hrp: str, data, const: int = BECH32_CONST):
    """The six checksum groups for this hrp and data part."""
    polymod = _polymod(_hrp_expand(hrp) + list(data) + [0, 0, 0, 0, 0, 0]) ^ const
    return [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]


def convertbits(data, frombits: int, tobits: int, pad: bool = True):
    """Regroup bits; with pad=False the leftover bits must be zero and few."""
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


def bech32_address(hrp: str, version: int, program: bytes) -> str:
    """A segwit address: Bech32 for witness v0, Bech32m for v1 and above."""
    groups = convertbits(program, 8, 5, True)
    if groups is None:  # unreachable: padding is allowed on this path
        raise ValueError("this witness program cannot be grouped")
    data = [version] + groups
    const = BECH32_CONST if version == 0 else BECH32M_CONST
    return hrp + "1" + "".join(_BECH32[d] for d in data + checksum(hrp, data, const))


def raw_bech32(hrp: str, data, const: int = BECH32_CONST) -> str:
    """An address from a data part that is already in 5-bit groups.

    For the deliberately broken cases: a valid checksum over invalid padding, or
    over a witness version that does not exist.
    """
    return hrp + "1" + "".join(_BECH32[d] for d in list(data) + checksum(hrp, data, const))


# --------------------------------------------------------------------------- #
# The vectors: fixed bytes, encoded at run time
# --------------------------------------------------------------------------- #

BODY20 = bytes(range(20))
BODY32 = bytes(range(32))

MAZA = base58check(50, BODY20)                    # MazaCoin P2PKH (version 50)
MAZA_P2SH = base58check(9, BODY20)                # MazaCoin P2SH (version 9)
MAZA_SEGWIT = bech32_address("maza", 0, BODY20)   # maza1..., Bech32
BTC_P2PKH = base58check(0, BODY20)                # 1...
BTC_P2SH = base58check(5, BODY20)                 # 3...
BTC_SEGWIT = bech32_address("bc", 0, BODY20)      # bc1q..., Bech32
BTC_TAPROOT = bech32_address("bc", 1, BODY32)     # bc1p..., Bech32m

# A recipient and a USDC contract override: obviously synthetic (one repeated
# digit), and used only as an environment value in the tests, never as a
# fixture default.
EVM_RECIPIENT = "0x" + "5" * 40
EVM_CONTRACT = "0x" + "8" * 40


class UsdcEnv:
    """Set the USDC contract/decimals environment for one test, and put it back.

    MAZA-S has no environment at all: it is a native transfer to the event's own
    address, so there is nothing to configure.
    """

    KEYS = ("POWWOW_USDC_CONTRACT", "POWWOW_USDC_DECIMALS")

    def __init__(self, contract=None, decimals=None):
        self.values = {"POWWOW_USDC_CONTRACT": contract, "POWWOW_USDC_DECIMALS": decimals}
        self.saved = {}

    def __enter__(self):
        for key in self.KEYS:
            self.saved[key] = os.environ.pop(key, None)
            value = self.values[key]
            if value is not None:
                os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False
