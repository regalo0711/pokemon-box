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


if __name__ == "__main__":
    unittest.main()
