#!/usr/bin/env python3
"""Check the verbatim upstream Omarchy CLI works with the headless server commands."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "builder/server/runtime"


class OmarchyServerCLITests(unittest.TestCase):
    def test_upstream_cli_is_pinned_without_modifications(self):
        lock = json.loads((ROOT / "builder/server/runtime-upstream.lock.json").read_text())
        script = RUNTIME / "upstream/bin/omarchy"
        self.assertEqual(hashlib.sha256(script.read_bytes()).hexdigest(), lock["files"]["bin/omarchy"])
        self.assertTrue(script.read_bytes().startswith(b"#!/bin/bash\n"))

    def test_server_commands_are_discovered_by_upstream_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            for source in [*(RUNTIME / "bin").glob("omarchy-*"), *(RUNTIME / "upstream/bin").glob("omarchy*")]:
                target = prefix / source.name
                shutil.copyfile(source, target)
                target.chmod(0o755)
            def cli(*args):
                return subprocess.run(
                    [str(prefix / "omarchy"), *args], capture_output=True, text=True, check=True
                ).stdout
            self.assertIn("passed (7 commands)", cli("commands", "--check"))
            commands = cli("commands")
            for name in ("update", "version", "snapshot", "server boot check",
                         "server migrate", "server repository"):
                self.assertIn("omarchy " + name, commands)
            self.assertIn("omarchy-update", cli("update", "--help"))
            self.assertIn("omarchy-version", cli("version", "--help"))
            self.assertRegex(cli("version"), r"^0\.2\.0-[0-9]+\n$")

    def test_package_recipe_installs_upstream_cli(self):
        recipe = (RUNTIME / "PKGBUILD").read_text()
        self.assertIn("find upstream/bin bin -maxdepth 1 -type f -exec install -m755", recipe)


if __name__ == "__main__":
    unittest.main(verbosity=2)
