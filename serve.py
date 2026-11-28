#!/usr/bin/env python3
"""Production entry point: run Powwow Hub from the directory this file lives in.

The systemd unit (deploy/powwow-hub.service.template, rendered by deploy/install.sh) starts this script by absolute
path, so it has to work from any working directory and with nothing installed:
the app uses only the Python standard library.
"""
from __future__ import annotations

import os
import sys


def main(argv: list = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    from powwow.__main__ import main as run

    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
