"""Strict check of a verification run's target (stage 3, temporary copy).

A manual run may name ``test_spreadsheet_id`` to work on a restricted
temporary copy of the official spreadsheet.  Before any other step touches
Sheets, this check stops the job unless the target is unmistakably such a
copy: a bare ID, never the official sheet, never a price-history file, and
the copy's title carries the verification marker.  Nothing is printed
except a pass/fail line (no ID, no cell value).
"""
import json
import os
import re
import sys

TITLE_MARKER = "検証用・一時"


class TestTargetError(RuntimeError):
    pass


def check(target_id: str, official_id: str, history_config: str, title: str) -> None:
    target = (target_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", target):
        raise TestTargetError("test_spreadsheet_id must be a bare spreadsheet ID")
    if target == (official_id or "").strip():
        raise TestTargetError("test_spreadsheet_id is the official spreadsheet")
    try:
        history = json.loads(history_config) if history_config.strip() else {}
    except json.JSONDecodeError as exc:
        raise TestTargetError(f"HISTORY_SPREADSHEETS unreadable: {exc}") from exc
    if target in {str(v).strip() for v in (history or {}).values()}:
        raise TestTargetError("test_spreadsheet_id is a price-history spreadsheet")
    if TITLE_MARKER not in (title or ""):
        raise TestTargetError(f"the target's title does not contain 「{TITLE_MARKER}」")


def main() -> int:
    from .sheets import SheetsClient
    target = os.environ.get("TEST_SPREADSHEET_ID", "")
    try:
        # ID checks first: never even open the official sheet as a "copy".
        check(target, os.environ.get("OFFICIAL_SPREADSHEET_ID", ""),
              os.environ.get("HISTORY_CONFIG", ""), TITLE_MARKER)
        title = SheetsClient(target.strip(), os.environ["ACCESS_TOKEN"]).metadata()[
            "properties"]["title"]
        check(target, os.environ.get("OFFICIAL_SPREADSHEET_ID", ""),
              os.environ.get("HISTORY_CONFIG", ""), title)
    except Exception as exc:
        print(f"::error title=検証用の対象を確認できません::{type(exc).__name__}: {exc}")
        return 1
    print("verification target: a temporary copy (title marker present, not official, not history)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
