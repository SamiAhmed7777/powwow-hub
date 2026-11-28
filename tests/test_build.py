"""The build fingerprint: what /api/health reports so two releases that share a
version label can still be told apart on the wire."""
import pathlib
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from helpers import call, make_app  # noqa: E402

from powwow import api  # noqa: E402

HEX16 = r"^[0-9a-f]{16}$"


class TestTreeDigest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)

    def write(self, rel, text="x\n"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_is_stable_and_16_hex(self):
        self.write("pkg/a.py")
        first = api.tree_digest(self.root)
        self.assertRegex(first, HEX16)
        self.assertEqual(api.tree_digest(self.root), first)

    def test_follows_file_bytes_and_file_names(self):
        a = self.write("pkg/a.py", "print(1)\n")
        first = api.tree_digest(self.root)
        self.write("pkg/a.py", "print(2)\n")
        second = api.tree_digest(self.root)
        self.assertNotEqual(second, first)  # same path, new bytes
        a.rename(self.root / "pkg" / "b.py")
        self.assertNotEqual(api.tree_digest(self.root), second)  # same bytes, new path
        self.write("pkg/static/app.css")
        self.assertNotEqual(api.tree_digest(self.root), second)  # an added file counts

    def test_ignores_bytecode_and_caches(self):
        self.write("pkg/a.py")
        first = api.tree_digest(self.root)
        self.write("pkg/__pycache__/a.cpython-312.pyc", "junk")
        self.write("pkg/sub/__pycache__/x.pyc", "junk")
        self.write("pkg/old.pyc", "junk")
        self.assertEqual(api.tree_digest(self.root), first)

    def test_depends_on_relative_paths_only(self):
        self.write("pkg/a.py", "one\n")
        self.write("pkg/static/js/app.js", "two\n")
        with tempfile.TemporaryDirectory() as other:
            shutil.copytree(self.root / "pkg", pathlib.Path(other) / "pkg")
            self.assertEqual(api.tree_digest(self.root), api.tree_digest(pathlib.Path(other)))

    def test_attached_file_counts_and_a_missing_one_is_skipped(self):
        self.write("pkg/a.py")
        serve = self.write("serve.py", "print('one')\n")
        bare = api.tree_digest(self.root)
        self.assertEqual(api.tree_digest(self.root, self.root / "nope.py"), bare)
        with_serve = api.tree_digest(self.root, serve)
        self.assertNotEqual(with_serve, bare)
        self.write("serve.py", "print('two')\n")
        self.assertNotEqual(api.tree_digest(self.root, serve), with_serve)


class TestHealthBuild(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_health_reports_the_build_of_the_running_package(self):
        app, _ = make_app(self._tmp.name)
        status, data, _ = call(app, "GET", "/api/health")
        self.assertEqual(status, 200)
        package = pathlib.Path(api.__file__).resolve().parent
        self.assertEqual(data.get("build"), api.tree_digest(package, package.parent / "serve.py"))
        self.assertRegex(data["build"], HEX16)

    def test_build_is_read_once_at_import_from_the_resolved_tree(self):
        package = pathlib.Path(api.__file__).resolve().parent
        self.assertEqual(api.BUILD, api.tree_digest(package, package.parent / "serve.py"))
        self.assertNotIn("__pycache__", package.parts)


if __name__ == "__main__":
    unittest.main()
