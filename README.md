# Powwow Hub

A small web app for a pow wow: attendees see Grand Entry times, register as
dancers, keep a pass with a QR code, follow contest points, and register a
campsite, a vendor booth or a drum group. Staff check dancers in at the arena
door, record placements and royalty points, check drum groups in for each
Grand Entry, and run the campground and the vendor row, all from a phone.

It is one Python process and one SQLite file. Python standard library only,
no build step, no npm, no containers.

## What it covers

| Need | Attendee side | Staff side |
| --- | --- | --- |
| Grand Entry times | Next session, countdown, full schedule, check-in window | Add, edit, archive sessions (time, notes) |
| Dancer check-in | Pass with contestant number + QR code | Check-in desk: number, QR code or camera link; undo; late/early confirm |
| Dancer category registration | Self-registration with phone verification; edit; withdraw | Desk registration, roster search, edit, withdraw/restore, categories |
| Dancer points | Own points ledger; standings by category | Place points (1st/2nd/3rd...), manual points with a reason, reverse an entry |
| Royalty points | Royalty standings | Candidates, points by session with a reason |
| Campsite registration and check-in | Register, pass with QR code, cancel | Waiting / checked in / checked out / cancelled; camp spot; notes |
| Vendors | Register (type, spaces, power, arrival day) and get a pass QR code | Status tabs, check-in with a booth, check-out, edit, desk registration |
| Drum groups | Register the group (leader, singers, drums) and get one pass QR code | Status tabs, check-in per Grand Entry with a drum/arbor, undo, points, edit, desk registration |

Contest styles: Men's Northern Traditional, Southern Traditional, Grass Dance,
Fancy Dance, Chicken Dance and Specials; Women's Northern Traditional, Southern
Traditional, Jingle Dress, Fancy Shawl and Specials. Co-ed contests cover all
styles.

## Run it

```
python3 serve.py --host 127.0.0.1 --port 8787 --data-dir ./data
# or: python3 -m powwow --host 127.0.0.1 --port 8787 --data-dir ./data
```

Open `http://127.0.0.1:8787/`. A fresh instance prints a one-time setup key in
its log and shows a setup page: enter the key, the event name, venue, dates,
time zone and a staff PIN. The key is deleted from the database once setup is
complete. `--print-setup-key` prints a pending key again.

Environment equivalents: `POWWOW_HOST`, `POWWOW_PORT`, `POWWOW_DATA_DIR`,
`POWWOW_SETUP_KEY`.

Bind to loopback and put a TLS reverse proxy in front. There is no TLS in the
app itself.

## Phones

The pages are written for a 390 px wide screen first, work in light and dark
mode, and install to a home screen (manifest + icon, no service worker). Staff
sign-in lasts 12 hours per device and is revoked by "Exit staff" or a PIN
change.

## How the pieces fit

- **`powwow/core.py`** is pure logic: validation, time rules, points, QR
  parsing. No network, clock or database access, so every rule is unit-tested.
- **`powwow/db.py`** owns the SQLite schema (`SCHEMA_VERSION = 1`). Reads run in
  autocommit; writes take a process-wide lock and an `IMMEDIATE` transaction,
  so contestant numbers and the points ledger are allocated one at a time.
- **`powwow/api.py`** is the HTTP layer: routing, staff sessions, rate limits,
  static files, security headers.
- **`powwow/static/`** is a no-build front end: native ES modules, a hash
  router (`app.js`), attendee views (`public.js`), staff views (`staff.js`),
  design tokens in `app.css`. `vendor/` holds the MIT-licensed QR encoder
  (kazuhikoarase/qrcode-generator) with its licence file.
- **`serve.py`** is the production entry point the systemd unit starts.

Public API (no sign-in):

```
GET    /api/health                     GET  /api/bootstrap
POST   /api/setup                      POST /api/dancers            (register)
POST   /api/dancers/lookup             GET  /api/dancers/<id>       PATCH/DELETE  (needs the pass token)
GET    /api/dancers/<id>/pass          GET  /api/dancers/<id>/points
GET    /api/standings
POST   /api/campsites                  GET/PATCH /api/campsites/<code>   POST /api/campsites/<code>/cancel
POST   /api/vendors                    GET/PATCH /api/vendors/<code>     POST /api/vendors/<code>/cancel
POST   /api/drum-groups                GET/PATCH /api/drum-groups/<code> POST /api/drum-groups/<code>/cancel
```

Staff API (bearer token from `POST /api/staff/session` with the PIN):

```
DELETE /api/staff/session              GET  /api/staff/summary        GET  /api/staff/audit
GET/POST /api/staff/dancers            GET/PATCH /api/staff/dancers/<id>
POST/GET/DELETE /api/staff/checkins    POST/GET/DELETE /api/staff/points
GET  /api/staff/campsites              PATCH /api/staff/campsites/<id>      POST .../<id>/<transition>
GET/POST /api/staff/vendors            GET/PATCH /api/staff/vendors/<id>    POST .../<id>/<transition>
GET/POST /api/staff/drum-groups        GET/PATCH /api/staff/drum-groups/<id>  POST .../<id>/checkin|checkout|cancel|reopen
DELETE /api/staff/drum-groups/<id>/checkins/<session>   (undo one Grand Entry check-in)
GET/POST/PATCH /api/staff/royalty
GET/PATCH /api/staff/event             POST /api/staff/event/pin
POST/PATCH/DELETE /api/staff/sessions  POST/PATCH/DELETE /api/staff/categories
```

Errors are always `{"error": {"code": "...", "message": "..."}}` with a
matching HTTP status.

`/api/health` also reports a `build`: the first 16 hex characters of a
SHA-256 over every file of the package (bytecode excluded) plus `serve.py`.
It is computed once at start-up from the files actually on disk, so two
releases can be told apart even when they carry the same version string.

## QR codes

A pass QR code contains a public identifier only, never a secret:
`PWH1-D-<contestant number>` for a dancer, `PWH1-C-<campsite code>` for a
campsite, `PWH1-V-<vendor code>` for a vendor and `PWH1-G-<drum group code>`
for a drum group. When the app is served over
http(s) the code is wrapped in a link (`<origin>/#/staffcheckin?s=PWH1-D-12`,
`#/staffcamps?s=` for a campsite, `#/staffvendors?s=` for a vendor,
`#/staffdrums?s=` for a drum group), so a
phone camera opens the matching staff page directly; a staff scanner that
reads the raw code gets the same result. Staff can also type the number or
code.

## Security and privacy

- The staff PIN is stored as a salted hash (PBKDF2). Guessing is rate limited
  (8 attempts per 5 minutes per address). Staff tokens live in the browser's
  local storage only.
- Registration asks for a phone number; the last four digits act as the
  pass's secret for later edits. Lookups by those digits are rate limited
  (20/minute), as are campsite, vendor and drum group lookups by code
  (300/minute each, shared by phones behind one address) and all anonymous
  writes (60/minute).
- `X-Forwarded-For` is trusted only when the TCP peer is loopback, that is,
  when the request arrived through the local reverse proxy.
- Security headers on every response: a strict Content-Security-Policy (no
  inline script or style, no third-party origins), `frame-ancestors 'none'`,
  `nosniff`, a restrictive `Referrer-Policy`, `Permissions-Policy`.
- Request bodies must carry `Content-Length` and are capped; chunked bodies
  are refused.

The database holds names and phone numbers of dancers, campers, vendors and
drum group leaders. Keep the instance private (tailnet or venue network), back
up the data directory, and delete it after the event if the organizers do not
need it.

## Tests

```
python3 -m unittest discover -s tests
```

300 tests on Python 3.12 and 3.14: core rules, every API route including the
permission boundaries (and databases written before the vendors table and
before drum groups existed, which must gain them without losing a row), the
real HTTP socket
server, the production entry point (`serve.py` started as a subprocess,
including one whole event over real HTTP: setup, registration, check-in,
points, royalty, campsite and vendor lifecycle, PIN change, sign-out), the
payment methods and the exact string each QR code encodes
(`tests/test_payments.py`, `tests/test_payment_api.py`,
`tests/test_payment_ui.py`), the
front-end sources (`tests/test_frontend.py`: routes, the QR grammar shared
with the server, labels, no inline style or handler, the phone-width rules),
the build fingerprint (`tests/test_build.py`), a WCAG contrast audit of
the colour tokens in both themes (`tests/test_contrast.py` reads the served
`app.css`), the page's head naming the event rather than the app
(`tests/test_page_meta.py`), and the deployment configuration, the unit
template and the installer agreeing with each other
(`tests/test_deploy_config.py`).

## Install it on your own server

Nothing special is needed: systemd, the usual Linux tools (coreutils, shadow-utils
for `useradd`, and `curl` for the health check). There is no deployment tool to
install and no DNS API to hold credentials for.

```
sudo deploy/install.sh --dry-run          # print the plan, change nothing
sudo deploy/install.sh                    # install it
```

The script creates the unprivileged `powwow` user, lays the app down under
`/opt/powwow-hub/releases/<stamp>` behind a `current` symlink, writes the
systemd unit from `deploy/powwow-hub.service.template`, starts the service, and
prints the one-time setup key and the URL to open.

It refuses to touch an installation that already exists, so it can never
overwrite a running instance. That also means it is an installer, not an
upgrader: to put a new version in place, use whatever tooling already deploys
your services, pointed at `deploy/powwow-hub.service.template` (or at the app's
entry point, `serve.py`).

### Where the values come from

`deploy/config.env` holds the defaults, one per line, and they describe a real
deployment rather than placeholders. The order of precedence is:

1. a flag (`--domain`, `--port`, `--prefix`, `--data-dir`, `--unit-dir`)
2. the environment (`POWWOW_DOMAIN=… sudo -E deploy/install.sh`)
3. `deploy/config.env`

There is no fourth level: if a value is missing from all three, the installer
refuses and says which one, before it changes anything.

The variables are the domain the site answers on, the app's name, the address
and port it listens on (the loopback only), where it is installed, where the
database lives, the service user, the service name, and where systemd keeps the
unit files.

### The reverse proxy

The app speaks plain HTTP on the loopback and nothing else. Anything that faces
the internet belongs in front of it. Caddy:

```
powwow.example.com {
	reverse_proxy 127.0.0.1:8830
}
```

nginx:

```
server {
	listen 443 ssl;
	server_name powwow.example.com;
	location / { proxy_pass http://127.0.0.1:8830; }
}
```

Point your DNS at the server, and keep the request-body cap on the public
site if the instance faces the internet.

### The first run

The first visit claims the instance. The one-time setup key is printed by:

```
sudo -u powwow /usr/bin/python3 /opt/powwow-hub/current/app/serve.py \
  --data-dir /var/lib/powwow-hub --print-setup-key
```

It is needed once, by the person setting the event up, and it is not a password
for the site. To start over for another event: stop the service, delete the
files in the data directory, start it again, and read a new key.

### Backups and the end of the event

The database holds names and phone numbers of dancers, campers, vendors and
drum group leaders. Back
up the data directory, and delete it after the event if the organizers do not
need it. If the instance faces the public internet, review the anonymous
endpoints first: dancer, campsite, vendor and drum group registration accept
writes from anyone who can reach the server.
