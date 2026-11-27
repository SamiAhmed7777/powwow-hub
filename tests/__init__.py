"""Test-suite package marker.

This file is deliberate: without it `tests/` is only a namespace package,
and any regular package named ``tests`` on sys.path (e.g.
/usr/local/lib/python3.12/dist-packages/tests on the system interpreter)
SHADOWS it, so ``python3 -m unittest tests.test_core`` fails with
"No module named 'tests.test_core'". As a regular package in the working
directory it wins. Do not remove.
"""
