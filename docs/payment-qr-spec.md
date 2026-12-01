# Payment QR spec

How Conference Hub turns "we take PayPal and MazaCoin" into a QR code a wallet
or a payment app reads and pays the right person. The model is deliberately
portable: `conference/payments.py` is pure standard library and imports nothing
from the application, so another project (Powwow Hub) copies that one file and
this document and gets the same codes.

A wrong character in a payment payload is worse than a code that does not scan:
a code that scans and pays the wrong address is silent. So every payload is
built by one function from a handle and an optional amount, and both are
validated first.

## The methods

| key        | label     | what a payer sends to                     | amount means        |
|------------|-----------|-------------------------------------------|---------------------|
| `mazacoin` | MazaCoin  | a MazaCoin base58 address (`M...`)        | MAZA                |
| `maza_s`   | MAZA-S    | a 0x AVAX C-Chain address                 | optional (native value) |
| `usdc`     | USDC      | a 0x recipient; the native Avalanche USDC contract is the default | US dollars (6 decimals) |
| `bitcoin`  | Bitcoin   | a base58 or bech32 address                | BTC                 |
| `paypal`   | PayPal    | a PayPal.me handle                        | US dollars          |
| `cashapp`  | Cash App  | a cashtag (no `$` is stored)              | US dollars          |
| `venmo`    | Venmo     | a Venmo username                          | US dollars          |

`PAYMENT_METHODS` is that order, and every list in the app (the org dashboard,
the public endpoint, the payer's picker) shows the methods in it.

## The payloads, exactly

`payment_payload(method, handle, amount="", label="")` returns one string. Empty
parameters are omitted, never written as empty values; `label` is
percent-encoded (`urllib.parse.quote`, safe `""`).

```
mazacoin  maza:<handle>[?amount=<amount>][&label=<label>]
maza_s    ethereum:<address>@43114[?value=<wei>]
usdc      ethereum:0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E@43114/transfer?address=<handle>&uint256=<atomic>
bitcoin   bitcoin:<handle>[?amount=<amount>][&label=<label>]
paypal    https://paypal.me/<handle>[/<amount>USD]
cashapp   https://cash.app/$<handle>[/<amount>]
venmo     https://venmo.com/u/<handle>[?txn=pay&amount=<amount>]
```

Worked examples:

| method  | handle / amount / label                   | payload |
|---------|-------------------------------------------|---------|
| mazacoin | `M7uBSTV2qNDHDe2tHfNMqhFkZucgRMpJQk`     | `maza:M7uBSTV2qNDHDe2tHfNMqhFkZucgRMpJQk` |
| mazacoin | same, `25`, `Dues 2026`                   | `maza:M7uBSTV2qNDHDe2tHfNMqhFkZucgRMpJQk?amount=25&label=Dues%202026` |
| maza_s  | `0x52908400098527886E0F7030069857D2E4169EE7`, `1.5` | `ethereum:0x52908400098527886E0F7030069857D2E4169EE7@43114?value=1500000000000000000` |
| bitcoin | `bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq`, `0.05` | `bitcoin:bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq?amount=0.05` |
| paypal  | `trihealth`, `25`                         | `https://paypal.me/trihealth/25USD` |
| cashapp | `$TriHealth`, `25`                        | `https://cash.app/$TriHealth/25` |
| venmo   | `Tri-Health`, `25`                        | `https://venmo.com/u/Tri-Health?txn=pay&amount=25` |

Notes that matter to a wallet:

- **`maza:`** is the BIP-21 shape MazaCoin inherits: the scheme, the address,
  then `amount` and `label` as query parameters. The amount is in MAZA, not in
  satoshi-like base units.
- **`bitcoin:`** is BIP-21 verbatim: `amount` in BTC (up to eight decimal
  places), `label` a note the wallet shows.
- **PayPal** takes the amount as the path segment with a `USD` suffix
  (`/25USD`). No label: the link has nowhere to carry one.
- **Cash App** takes the cashtag in the path with its `$`, and the amount as the
  next segment. No label.
- **Venmo** takes the username in the path and a pay link's `txn=pay` plus
  `amount`. No label.
- **USDC** is an EIP-681 ERC-20 transfer (unlike MAZA-S's native transfer), to the native Avalanche
  USDC contract (`0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E`, six decimals). The
  contract and decimals are overridable (`CONFERENCE_USDC_CONTRACT`,
  `CONFERENCE_USDC_DECIMALS`), but the emitted chain id stays 43114, so an
  override targets a different contract on Avalanche C-Chain, not another chain.

## EIP-681 and MAZA-S

MAZA-S is a simple AVAX C-Chain address: an EIP-681 **native transfer** to the organization's
0x address on Avalanche C-Chain.

```
ethereum:<address>@<chain id>[?value=<wei>]
```

- `43114` — Avalanche C-Chain **mainnet** (what the app writes).
- `43113` — Avalanche **Fuji** testnet (`MAZA_S_CHAIN_ID_FUJI`).

The address is the organization's own 0x recipient; a wallet sends to it on Avalanche C-Chain. An
optional amount is the native value, in wei (`amount × 10^18`). No token contract is involved, so
there is nothing to configure: the operator chose this simple address format for MAZA-S. (A
contract-based ERC-20 transfer can be layered on later without changing the method key.)

## USDC (a stablecoin, ERC-20)

USDC is an ERC-20 token, so its code is an EIP-681 **ERC-20 transfer** to the token contract:

```
ethereum:0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E@43114/transfer?address=<recipient>&uint256=<atomic amount>
```

The native Avalanche USDC contract (`0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E`, **6 decimals**)
is the default, so it works with no configuration; the contract and decimals are overridable
(`CONFERENCE_USDC_CONTRACT`, `CONFERENCE_USDC_DECIMALS`), and the emitted chain id stays 43114.

## Validation

`validate_handle(method, handle)` returns the handle in the form the payload
uses, or raises `ApiError(400, ...)`. Whitespace around a handle is stripped;
nothing else is changed.

| method   | rule |
|----------|------|
| mazacoin | decoded as Base58Check (version byte 50 P2PKH or 9 P2SH; the 4-byte double-SHA256 checksum must hold) or Bech32/Bech32m on HRP `maza` |
| maza_s   | `^0x[0-9a-fA-F]{40}$`; the case is kept, because an EIP-55 checksum lives in it |
| usdc     | `^0x[0-9a-fA-F]{40}$` (an Avalanche C-Chain recipient; the same 0x rule as MAZA-S) |
| bitcoin  | decoded as Base58Check (version 0 P2PKH or 5 P2SH) or Bech32/Bech32m on HRP `bc`; one wrong character fails the checksum |
| paypal   | `^[A-Za-z0-9._-]{1,64}$` |
| cashapp  | one leading `$` is dropped, then `^[A-Za-z0-9]{1,32}$` |
| venmo    | `^[A-Za-z0-9_-]{1,64}$` (a typed `@` is **not** part of the handle and is refused) |

For the segwit forms the Bech32/Bech32m checksum is verified, the 5-bit groups are converted to
the witness program with strict padding (BIP173 `convertbits`, pad rejected: no non-zero padding,
at most four padding bits), and the decoded byte length is checked (20 or 32 for v0, 2..40 for
v1+). A code that passes the checksum but has invalid padding is refused.

`validate_amount(amount)` returns `""` or a plain decimal matching
`^\d+(\.\d{1,8})?$` (at most 24 characters), or raises `ApiError(400, ...)`.
`None` and `""` mean "no amount". A whole number sent as a JSON number is read;
anything with a sign, an exponent, a thousands separator or more than eight
decimal places is refused.

A label is at most `LABEL_MAX` (80) characters and is percent-encoded into the
payload where the scheme has a label.

## In the app

- An organization stores its methods in `org_payment_methods` (schema 8), one
  row per `(org_id, method)`.
- `GET /o/<code>/api/org/payment-methods` (org session) lists them;
  `POST` adds or replaces one (owner or admin only); `DELETE
  /o/<code>/api/org/payment-methods/<method>` removes one (owner or admin).
- `GET /e/<code>/api/payment-methods` is public and lists the **enabled**
  methods of the event's organization, each with the payload already built. A
  standalone event (no organization) answers `[]`.
- The page draws each payload with the same vendored QR encoder the passes use,
  asking it for the smallest symbol the payload fits.

## Reuse in another project

1. Copy `conference/payments.py` **verbatim**. It imports only `hashlib`, `os`,
   `typing` and `urllib.parse`; it has no application imports, no database, no
   HTTP and no clock.
2. Copy this document beside it, so the payload grammar and the validation
   rules travel with the code.
3. Store a row per method with at least `method`, `handle`, `label`, `amount`
   and `enabled`; build the code with
   `payments.payment_payload(method, handle, amount, label)`.
4. MAZA-S needs no configuration (a simple AVAX C-Chain address). USDC defaults
   to the native Avalanche USDC contract; override it with
   `CONFERENCE_USDC_CONTRACT` and `CONFERENCE_USDC_DECIMALS` for a different USDC.
5. If your framework has its own client-error type, catch
   `payments.ApiError` (it carries `status`, `code`, `message` and a `payload()`
   shaped like Conference Hub's) and re-raise your own — that is the only line
   of glue Conference Hub itself needed.
6. Keep `PAYMENT_METHODS` as the one order every list uses, and never hand a
   disabled method to a payer.

## How Powwow Hub applies this document

Everything above is the Conference Hub specification, copied unchanged so the
payload grammar and the validation rules travel with the code. Powwow Hub is one
event with no organizations, so only the following differ:

| Conference Hub | Powwow Hub |
|----------------|------------|
| `org_payment_methods` (schema 8), one row per `(org_id, method)` | `payment_methods`, one row per `method`: the methods *this event* accepts |
| `GET`/`POST`/`DELETE /o/<code>/api/org/payment-methods` (org session; owner or admin) | `GET`/`POST /api/staff/payment-methods`, `DELETE /api/staff/payment-methods/<method>` (staff PIN session) |
| `GET /e/<code>/api/payment-methods` (public) | `GET /api/payment-methods` (public) |
| `CONFERENCE_USDC_CONTRACT`, `CONFERENCE_USDC_DECIMALS` | `POWWOW_USDC_CONTRACT`, `POWWOW_USDC_DECIMALS` (same native Avalanche USDC default, 6 decimals) |

MAZA-S is the same native transfer in both apps: `ethereum:<address>@43114`,
with an optional `?value=<wei>`. There is no token contract, no decimals and no
environment variable for it; a MAZA-S handle that is not a `0x` Avalanche
C-Chain address is refused exactly as the validation table above says. USDC
remains the ERC-20 transfer described above; only its two environment-variable
names differ, and a deployment sets them in `/etc/powwow-hub.env`
(`EnvironmentFile=-` in `deploy/powwow-hub.service.template`), never in the
source.

The payloads, the `PAYMENT_METHODS` order, the amount rules and the Base58Check
and Bech32/Bech32m validation are otherwise identical to Conference Hub.
