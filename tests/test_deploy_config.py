"""The deploy configuration, the unit template and the installer must agree.

A deployment that reads a variable the config does not define, or a unit template whose
placeholders are not all filled, fails at the worst moment: on someone else's server, at
the first install. These checks catch it here instead.
"""
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
CONFIG = DEPLOY / "config.env"
TEMPLATE = DEPLOY / "powwow-hub.service.template"
INSTALL = DEPLOY / "install.sh"

# The variables the installer may read. Every one of them must be defined by config.env.
REQUIRED = (
    "POWWOW_DOMAIN", "POWWOW_APP_NAME", "POWWOW_BIND", "POWWOW_PORT", "POWWOW_INSTALL_DIR",
    "POWWOW_DATA_DIR", "POWWOW_SERVICE_USER", "POWWOW_SERVICE_GROUP", "POWWOW_SERVICE_NAME",
    "POWWOW_UNIT_PATH", "POWWOW_ENV_FILE", "POWWOW_PROXY",
)


def config_values():
    """The defaults in config.env, as a dict (the file is shell, but these are plain lines)."""
    values = {}
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        # a note on the same line is not part of the value; the shell agrees, but a reader
        # that does not strip it would read the note as the value.
        value = value.split(" #", 1)[0].strip()
        values[name.strip()] = value.strip().strip('"')
    return values


class DeployConfig(unittest.TestCase):
    def test_config_defines_every_variable_the_installer_reads(self):
        values = config_values()
        missing = [name for name in REQUIRED if name not in values]
        self.assertEqual([], missing, "config.env does not define: %r" % missing)
        for name, value in values.items():
            self.assertTrue(value, "config.env leaves %s empty" % name)

    def test_the_installer_reads_no_variable_the_config_does_not_define(self):
        text = INSTALL.read_text(encoding="utf-8")
        used = set(re.findall(r"(POWWOW_[A-Z_]+)", text))
        defined = set(config_values())
        self.assertEqual(set(), used - defined, "the installer reads variables config.env does not define")

    def test_the_unit_template_renders_without_a_placeholder_left_over(self):
        values = config_values()
        # the template names the values short; the config names them long
        short = {
            "APP_NAME": values["POWWOW_APP_NAME"], "SERVICE_USER": values["POWWOW_SERVICE_USER"],
            "SERVICE_GROUP": values["POWWOW_SERVICE_GROUP"], "INSTALL_DIR": values["POWWOW_INSTALL_DIR"],
            "ENV_FILE": values["POWWOW_ENV_FILE"], "BIND": values["POWWOW_BIND"],
            "PORT": values["POWWOW_PORT"], "DATA_DIR": values["POWWOW_DATA_DIR"],
        }
        rendered = TEMPLATE.read_text(encoding="utf-8")
        for name, value in short.items():
            rendered = rendered.replace("@%s@" % name, value)
        left = re.findall(r"@[A-Z_]+@", rendered)
        self.assertEqual([], left, "the rendered unit still holds: %r" % left)
        # the paths that matter must really be in the unit
        self.assertIn("WorkingDirectory=%s/current/app" % values["POWWOW_INSTALL_DIR"], rendered)
        self.assertIn("--data-dir %s" % values["POWWOW_DATA_DIR"], rendered)
        self.assertIn("--port %s" % values["POWWOW_PORT"], rendered)
        self.assertIn("User=%s" % values["POWWOW_SERVICE_USER"], rendered)

    def test_the_installer_is_valid_shell_and_uses_only_standard_tools(self):
        run = subprocess.run(["bash", "-n", str(INSTALL)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        text = INSTALL.read_text(encoding="utf-8")
        declared = re.findall(r'REQUIRED_BINARIES="([^"]+)"', text)
        self.assertEqual(1, len(declared), "the installer must declare its tools in one place")
        for tool in declared[0].split():
            self.assertNotIn("/", tool, "a declared tool must be a plain command name: %r" % tool)
            self.assertNotIn(".", tool, "a declared tool must be a plain command name: %r" % tool)
        for path in re.findall(r"/(?:root|home)/[^\s\"']+", text):
            self.fail("the installer must not reach into a home directory: %r" % path)

    def test_a_dry_run_prints_the_plan_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = os.path.join(tmp, "opt")
            data = os.path.join(tmp, "data")
            units = os.path.join(tmp, "units")
            before = sorted(os.listdir(tmp))
            run = subprocess.run(
                ["bash", str(INSTALL), "--dry-run", "--prefix", prefix, "--data-dir", data,
                 "--unit-dir", units],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("== the plan ==", run.stdout)
            self.assertIn("== dry run: nothing was changed ==", run.stdout)
            self.assertEqual(before, sorted(os.listdir(tmp)), "the dry run wrote something")
            self.assertFalse(os.path.exists(prefix))
            self.assertFalse(os.path.exists(data))
            self.assertFalse(os.path.exists(units))

    def test_the_installer_refuses_to_touch_an_existing_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = os.path.join(tmp, "opt")
            units = os.path.join(tmp, "units")
            os.makedirs(prefix)
            run = subprocess.run(
                ["bash", str(INSTALL), "--dry-run", "--prefix", prefix, "--unit-dir", units],
                capture_output=True, text=True, timeout=120)
            self.assertNotEqual(run.returncode, 0, "it installed over an existing prefix")
            self.assertIn("already exists", run.stdout + run.stderr)

    def test_it_refuses_an_existing_unit_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            units = os.path.join(tmp, "units")
            os.makedirs(units)
            with open(os.path.join(units, "powwow-hub.service"), "w") as handle:
                handle.write("[Unit]\n")
            run = subprocess.run(
                ["bash", str(INSTALL), "--dry-run", "--prefix", os.path.join(tmp, "opt"),
                 "--unit-dir", units],
                capture_output=True, text=True, timeout=120)
            self.assertNotEqual(run.returncode, 0, "it installed over an existing unit")
            self.assertIn("already exists", run.stdout + run.stderr)

    def test_the_defaults_are_a_real_deployment_not_a_placeholder(self):
        values = config_values()
        self.assertNotIn("example.com", values["POWWOW_DOMAIN"])
        self.assertTrue(values["POWWOW_DOMAIN"].startswith("powwow."), values["POWWOW_DOMAIN"])
        self.assertTrue(values["POWWOW_INSTALL_DIR"].startswith("/"))
        self.assertTrue(values["POWWOW_DATA_DIR"].startswith("/"))
        self.assertEqual("127.0.0.1", values["POWWOW_BIND"], "the app must not face the internet directly")


if __name__ == "__main__":
    unittest.main()
