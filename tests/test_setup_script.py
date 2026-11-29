"""Tests for the one-time Linux/macOS setup script.

The whole module is skipped when ``bash`` is not installed or cannot run; on
Windows ``bash`` often resolves to the WSL launcher even without an installed
distribution. The native Windows setup is documented in
``docs/windows-guide.md``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "setup.sh"


def _usable_bash() -> str | None:
    """Return the bash executable only when it actually runs here.

    On Windows ``bash`` is usually the WSL launcher, which exists even when no
    distribution is installed; invoking it then fails with a relay error.
    """
    candidate = shutil.which("bash")
    if candidate is None:
        return None
    try:
        result = subprocess.run(
            [candidate, "-c", "exit 0"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return candidate if result.returncode == 0 else None


BASH = _usable_bash()


@unittest.skipUnless(BASH, "bash is required to test setup.sh")
class SetupScriptTests(unittest.TestCase):
    """Validate the script without creating a real virtualenv."""

    def test_script_exists_and_is_executable(self) -> None:
        self.assertTrue(SETUP.is_file())
        if os.name == "posix":
            self.assertTrue(os.access(SETUP, os.X_OK))

    def test_shell_syntax(self) -> None:
        result = subprocess.run(
            [BASH, "-n", str(SETUP)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_help(self) -> None:
        result = subprocess.run(
            [BASH, str(SETUP), "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--recreate", result.stdout)
        self.assertIn("--configure", result.stdout)

    def test_unknown_option_fails(self) -> None:
        result = subprocess.run(
            [BASH, str(SETUP), "--not-an-option"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Opción desconocida", result.stderr)


if __name__ == "__main__":
    unittest.main()
