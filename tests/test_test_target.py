"""The verification-run target check (temporary copy only)."""
import unittest
from pathlib import Path

from pokemon_box.test_target import TITLE_MARKER, TestTargetError, check

OFFICIAL = "OFFICIALofficialOFFICIALofficial12"
COPY = "COPYcopyCOPYcopyCOPYcopyCOPYcopy34"
HISTORY = '{"2026下期": "HISTORYhistoryHISTORYhistory56"}'


class TestTargetTests(unittest.TestCase):
    def test_a_marked_copy_passes(self):
        check(COPY, OFFICIAL, HISTORY, f"【{TITLE_MARKER}】POKEMON BOX")

    def test_the_official_or_a_history_sheet_is_refused(self):
        for target in (OFFICIAL, f" {OFFICIAL} ", "HISTORYhistoryHISTORYhistory56"):
            with self.assertRaises(TestTargetError):
                check(target, OFFICIAL, HISTORY, f"【{TITLE_MARKER}】")

    def test_unmarked_title_url_or_short_id_is_refused(self):
        with self.assertRaises(TestTargetError):
            check(COPY, OFFICIAL, HISTORY, "POKEMON BOX のコピー")
        for bad in ("https://docs.google.com/spreadsheets/d/x", "abc", ""):
            with self.assertRaises(TestTargetError):
                check(bad, OFFICIAL, HISTORY, TITLE_MARKER)

    def test_workflow_checks_before_the_first_sheet_access(self):
        text = Path(".github/workflows/sheets-test.yml").read_text(encoding="utf-8")
        self.assertLess(text.index("python3 -m pokemon_box.test_target"),
                        text.index("Read-only Google Sheets connection test"))
        self.assertIn("HISTORY_SPREADSHEETS: ${{ inputs.test_spreadsheet_id == '' && "
                      "vars.HISTORY_SPREADSHEETS || '' }}", text)
        # Scheduled runs have no inputs: the official sheet stays the default.
        self.assertIn("${{ inputs.test_spreadsheet_id || vars.SPREADSHEET_ID }}", text)


class BranchGuardTests(unittest.TestCase):
    """A run from any branch but main needs a temporary copy; then the price
    history is never written (reading it for 7日前価格 is allowed)."""

    def setUp(self):
        self.text = Path(".github/workflows/sheets-test.yml").read_text(encoding="utf-8")

    def guard_script(self):
        start = self.text.index("- name: Refuse a non-main branch without a temporary copy")
        block = self.text[start:self.text.index("- name:", start + 10)]
        lines = block.split("run: |\n", 1)[1].splitlines()
        script = []
        for line in lines:
            if not line.startswith(" " * 10):
                break  # end of the run block
            script.append(line[10:])
        return "\n".join(script)

    def run_guard(self, ref, test_id):
        import os
        import subprocess
        env = {**os.environ, "REF": ref, "TEST_ID": test_id}
        return subprocess.run(["bash", "-c", self.guard_script()], env=env,
                              capture_output=True, text=True).returncode

    def test_the_guard_comes_right_after_the_start_time(self):
        # Second step (the first only records the job start time): before
        # checkout, authentication and any Sheets access.
        steps = self.text.index("    steps:")
        first = self.text.index("      - name:", steps)
        second = self.text.index("      - name:", first + 10)
        self.assertEqual(second, self.text.index("      - name: Refuse a non-main branch"))
        self.assertLess(second, self.text.index("Check out repository"))
        self.assertLess(second, self.text.index("Authenticate Google Cloud"))

    def test_main_runs_with_or_without_a_copy(self):
        self.assertEqual(self.run_guard("refs/heads/main", ""), 0)
        self.assertEqual(self.run_guard("refs/heads/main", COPY), 0)

    def test_another_branch_needs_a_copy(self):
        for ref in ("refs/heads/dev7/layout", "refs/heads/main-test", "refs/tags/v1",
                    "refs/pull/1/merge"):
            for blank in ("", "  ", "\t"):
                self.assertEqual(self.run_guard(ref, blank), 1, (ref, blank))
            self.assertEqual(self.run_guard(ref, COPY), 0, ref)

    def test_history_is_never_written_with_a_copy(self):
        import re
        # Every step that gets the history destination gets it empty while a
        # copy is named; only the read-only 7日前 source keeps it.
        for line in re.findall(r"^\s*HISTORY_SPREADSHEETS:.*$", self.text, re.M):
            self.assertIn("inputs.test_spreadsheet_id == '' && vars.HISTORY_SPREADSHEETS || ''",
                          line)
        self.assertIn("HISTORY_READ_SPREADSHEETS: ${{ vars.HISTORY_SPREADSHEETS }}", self.text)

    def test_no_spreadsheet_id_in_the_workflow(self):
        import re
        # IDs come only from repository variables and the run's input.
        self.assertFalse(re.search(r"[A-Za-z0-9_-]{40,}", self.text))


if __name__ == "__main__":
    unittest.main()
