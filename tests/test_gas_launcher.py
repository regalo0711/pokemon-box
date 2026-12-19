"""起動用GAS（gas/launcher.gs）の純粋な関数を macOS の JavaScript で試験する."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "gas" / "launcher.gs").read_text(encoding="utf-8")


class LauncherTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("osascript"), "osascript (macOS) only")
    def test_slots_resale_and_deadline(self):
        checks = (ROOT / "tests" / "gas_launcher_checks.js").read_text(encoding="utf-8")
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as handle:
            handle.write(SOURCE + "\n" + checks)
            handle.flush()
            out = subprocess.run(["osascript", "-l", "JavaScript", handle.name],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip() or out.stderr.strip(), "OK")

    def test_the_token_never_reaches_a_cell_or_log(self):
        self.assertIn("getProperty('GITHUB_TOKEN')", SOURCE)
        import re
        for call in re.findall(r"(?:console\.log|setValue)\(([^;]*)\);", SOURCE):
            code = re.sub(r"'[^']*'", "''", call)  # string literals are fixed text
            self.assertNotRegex(code, r"\btoken\b", call)
        self.assertEqual(SOURCE.count("newTrigger("), 1)  # one trigger only
        self.assertNotIn("everyMinutes(1)", SOURCE)
