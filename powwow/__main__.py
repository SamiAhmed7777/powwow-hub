"""Run the server: python3 -m powwow --host 127.0.0.1 --port 8787 --data-dir ./data"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .api import APP_NAME, SETUP_KEY_OPEN, App, serve
from .db import Database


def build_parser() -> argparse.ArgumentParser:
    env = os.environ
    parser = argparse.ArgumentParser(
        prog="powwow",
        description="{}: Grand Entry schedule, dancer check-in, points and campsites.".format(APP_NAME),
    )
    parser.add_argument(
        "--host",
        default=env.get("POWWOW_HOST", "127.0.0.1"),
        help="bind address (default 127.0.0.1; put a TLS reverse proxy in front)",
    )
    parser.add_argument("--port", type=int, default=int(env.get("POWWOW_PORT", "8787")))
    parser.add_argument(
        "--data-dir",
        default=env.get("POWWOW_DATA_DIR", str(Path.cwd() / "data")),
        help="where the SQLite file lives (default ./data)",
    )
    parser.add_argument(
        "--setup-key",
        default=env.get("POWWOW_SETUP_KEY"),
        help="one-time setup key for a fresh instance; '{}' disables the key check".format(SETUP_KEY_OPEN),
    )
    parser.add_argument(
        "--print-setup-key",
        action="store_true",
        help="print the pending setup key, if any, and exit",
    )
    parser.add_argument("--version", action="version", version="{} {}".format(APP_NAME, __version__))
    return parser


def build_app(args: argparse.Namespace) -> App:
    db = Database(os.path.join(args.data_dir, "powwow.sqlite3"))
    return App(db, Path(__file__).resolve().parent / "static", setup_key=args.setup_key)


def main(argv: list = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        app = build_app(args)
    except SystemExit as exc:  # database newer than this build
        print(exc, file=sys.stderr)
        return 2
    hint = app.setup_key_hint()
    if args.print_setup_key:
        if not hint or hint == SETUP_KEY_OPEN:
            print("no pending setup key", file=sys.stderr)
            return 1
        print(hint)
        return 0
    if hint and hint != SETUP_KEY_OPEN:
        print(
            "[setup] no event configured yet. One-time setup key: {} (also: --print-setup-key)".format(hint),
            file=sys.stderr,
        )
    server = serve(app, args.host, args.port)
    print(
        "{} {} listening on http://{}:{} (data: {})".format(APP_NAME, __version__, args.host, args.port, app.db.path),
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
