"""Sheet-owned cells (当店買取 columns, the 当店買取設定 area of 設定・ログ) never
reach a backup, artifact, report, summary or log, and restore leaves them be.

All numbers below are dummies (no real rate or price)."""
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from pokemon_box.backup import create_backup, load_backup, save_backup, verify_backup
from pokemon_box.migration import migrate
from pokemon_box.pipeline import _print_restore_plan
from pokemon_box.private_area import PRIVATE_MARKER, check_backup_file, main, private_columns
from pokemon_box.restore import compare, plan_restore, restore
from pokemon_box.sheet_schema import COMPARISON_SHEET, LOG_SHEET, column_letter

from test_backup_restore import NOW, decorated_legacy

SECRET_RATE = 0.123456
SECRET_PRICE = 987654
SECRET_TEXT = "ダミー非公開ラベル"
OWN_FORMULA = '={"当店買取・シュリンクあり"; MAP(D2:D, LAMBDA(p, p*0.123456))}'
SECRETS = ("0.123456", "987654", "876543", "ダミー非公開ラベル", "MAP(", "LAMBDA", "0.654321")


def add_private_cells(client, *, own_heading_as_value=True):
    """Two own columns at B and C of BOX価格比較, and a private area right of
    設定・ログ's last column (marker, items, dummy numbers, input rule, colour)."""
    cid, lid = client.ids[COMPARISON_SHEET], client.ids[LOG_SHEET]
    client.batch_update([{"insertDimension": {"range": {
        "sheetId": cid, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 3}}}])
    rows = client.grids[COMPARISON_SHEET]
    rows[0][1] = "当店買取・シュリンクあり" if own_heading_as_value else OWN_FORMULA
    rows[0][2] = "当店買取・シュリンクなし"
    for r in range(1, len(rows)):
        rows[r][1], rows[r][2] = SECRET_PRICE, 876543
    width = client.column_counts[LOG_SHEET]
    client.batch_update([{"appendDimension": {"sheetId": lid, "dimension": "COLUMNS",
                                              "length": 4}}])
    marker = width + 1  # one empty column before the marker, like U/V
    log = client.grids[LOG_SHEET]
    for row in log:
        row += [""] * (marker + 3 - len(row))
    log[0][marker], log[0][marker + 1], log[0][marker + 2] = PRIVATE_MARKER, SECRET_TEXT, "下落"
    log[1][marker + 1], log[1][marker + 2] = SECRET_RATE, "=0.654321*2"
    client.meta[LOG_SHEET]["validation"][(0, marker + 2)] = {"condition": {
        "type": "ONE_OF_LIST", "values": [{"userEnteredValue": "0.123456"}]}}
    client.meta[LOG_SHEET]["rules"].append({
        "ranges": [{"sheetId": lid, "startRowIndex": 1, "endRowIndex": 5,
                    "startColumnIndex": marker + 1, "endColumnIndex": marker + 2}],
        "booleanRule": {"condition": {"type": "NUMBER_GREATER",
                                      "values": [{"userEnteredValue": "0.123456"}]},
                        "format": {"backgroundColor": {"red": 1}}}})
    return marker


def private_state(client, marker):
    """Everything sheet-owned, to check restore left it exactly as it was."""
    box = client.grids[COMPARISON_SHEET]
    heads = [str(h) for h in box[0]]
    own = [i for i, h in enumerate(heads) if h.startswith("当店買取")]
    log = client.grids[LOG_SHEET]
    col = next(c for c, v in enumerate(log[0]) if v == PRIVATE_MARKER)
    def trim(rows):
        rows = [list(r) for r in rows]
        for r in rows:
            while r and r[-1] in ("", None):
                r.pop()
        while rows and not rows[-1]:
            rows.pop()
        return rows
    return (trim([[row[c] if c < len(row) else "" for c in own] for row in box]),
            trim([row[col:] for row in log]),
            # relative to the marker: deleting inserted columns left of it moves it
            {(k[0], k[1] - col): v for k, v in client.meta[LOG_SHEET]["validation"].items()
             if k[1] >= col},
            [(r["ranges"][0]["startColumnIndex"] - col, r["booleanRule"])
             for r in client.meta[LOG_SHEET]["rules"]
             if r["ranges"][0].get("startColumnIndex", 0) >= col])


def assert_clean(test, text):
    for secret in SECRETS:
        test.assertNotIn(secret, text)


class PrivateColumnsTests(unittest.TestCase):
    def test_detection(self):
        self.assertEqual(private_columns(COMPARISON_SHEET, ["商品名", "当店買取・未開封", "x"]), [1, 2])
        self.assertEqual(private_columns(COMPARISON_SHEET, ["商品名", "当店買取・未開封", "商品ID"]), [1])
        self.assertEqual(private_columns(COMPARISON_SHEET, ["商品名", "#REF!"], 2,
                                         {1: OWN_FORMULA}), [1])
        self.assertEqual(private_columns(LOG_SHEET, ["店舗名", "", PRIVATE_MARKER], 6), [2, 3, 4, 5])
        self.assertEqual(private_columns(LOG_SHEET, ["当店買取・未開封"], 3), [])


class BackupRedactionTests(unittest.TestCase):
    def setUp(self):
        self.client = decorated_legacy()
        migrate(self.client)
        self.marker = add_private_cells(self.client)

    def test_backup_file_and_artifact_dir_hold_no_private_cell(self):
        document = create_backup(self.client, now=NOW)
        assert_clean(self, json.dumps(document, ensure_ascii=False))
        body = verify_backup(document)
        self.assertEqual(body["format"], 2)
        box, log = body["sheets"][COMPARISON_SHEET], body["sheets"][LOG_SHEET]
        self.assertEqual(box["private_columns"], [1, 2])
        self.assertEqual(box["values"][0][1:3], ["当店買取・シュリンクあり", "当店買取・シュリンクなし"])
        self.assertEqual(log["values"][0][self.marker], PRIVATE_MARKER)
        self.assertEqual(len(log["private_conditional_format_indices"]), 1)
        with tempfile.TemporaryDirectory() as tmp:
            save_backup(document, Path(tmp) / "pre-migration-x.json")
            for path in Path(tmp).rglob("*"):
                assert_clean(self, path.read_text(encoding="utf-8"))
            self.assertEqual(check_backup_file(Path(tmp) / "pre-migration-x.json"), [])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(Path(tmp) / "pre-migration-x.json")]), 0)
            assert_clean(self, out.getvalue())

    def test_own_heading_hidden_behind_a_formula_is_still_dropped(self):
        client = decorated_legacy()
        migrate(client)
        add_private_cells(client, own_heading_as_value=False)
        text = json.dumps(create_backup(client, now=NOW), ensure_ascii=False)
        assert_clean(self, text)
        self.assertNotIn('"当店買取・シュリンクあり"', text)

    def test_format1_file_with_private_cells_is_redacted_on_load_and_flagged(self):
        # A backup written by the old code (format 1) with the private cells in it.
        from pokemon_box import backup as backup_module
        original = backup_module.redact_sheet
        backup_module.redact_sheet = lambda name, sheet: sheet
        try:
            document = create_backup(self.client, now=NOW)
        finally:
            backup_module.redact_sheet = original
        document["backup"]["format"] = 1
        text = json.dumps(document["backup"], ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        document["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.assertIn("987654", json.dumps(document, ensure_ascii=False))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(check_backup_file(path))      # the upload guard refuses it
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(path)]), 1)
            assert_clean(self, out.getvalue())
            body = load_backup(path)
        assert_clean(self, json.dumps(body, ensure_ascii=False))


class RestoreLeavesPrivateCellsTests(unittest.TestCase):
    def private_writes(self, client, start, marker):
        """Value writes that touched own columns (B:C) or the private area."""
        hits = []
        for rng in client.writes[start:]:
            sheet, _, cells = rng.rpartition("!")
            first, _, last = cells.partition(":")
            c1 = "".join(ch for ch in first if ch.isalpha())
            c2 = "".join(ch for ch in (last or first) if ch.isalpha())
            if sheet.strip("'") == LOG_SHEET and len(c2) >= len(column_letter(marker)) \
                    and c2 >= column_letter(marker):
                hits.append(rng)
            if sheet.strip("'") == COMPARISON_SHEET and c1 <= "C" and len(c1) == 1 \
                    and (len(c2) > 1 or c2 >= "B"):
                hits.append(rng)
        return hits

    def test_v2_backup_restore_with_discard_changes_keeps_private_cells(self):
        client = decorated_legacy()
        migrate(client)
        marker = add_private_cells(client)
        document = create_backup(client, now=NOW)
        # After the backup: a GitHub cell changes, and the shop edits its rates.
        client.grids[LOG_SHEET][1][9] = "担当者メモ"
        client.grids[LOG_SHEET][1][marker + 1] = 0.123457
        client.grids[COMPARISON_SHEET][1][1] = 987655
        before = private_state(client, marker)
        steps = plan_restore(client, document)
        self.assertEqual([c["heading"] for c in steps["changes"]], ["備考"])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            _print_restore_plan(steps)
        assert_clean(self, out.getvalue())
        self.assertNotIn("987655", out.getvalue())
        start, requests = len(client.writes), len(client.requests)
        with tempfile.TemporaryDirectory() as tmp:
            result = restore(client, document, discard_changes=True, pre_restore_dir=Path(tmp))
            for path in Path(tmp).rglob("*"):
                text = path.read_text(encoding="utf-8")
                assert_clean(self, text)
                self.assertNotIn("987655", text)
                self.assertNotIn("0.123457", text)
        printed = json.dumps(result, ensure_ascii=False, default=str)
        assert_clean(self, printed)
        self.assertEqual(private_state(client, marker), before)
        self.assertEqual(client.grids[LOG_SHEET][1][9], document["backup"]["sheets"][LOG_SHEET]
                         ["values"][1][9])
        self.assertEqual(self.private_writes(client, start, marker), [])
        for request in client.requests[requests:]:
            (kind, body), = request.items()
            self.assertNotEqual(kind, "deleteDimension", request)
        self.assertEqual(compare(document["backup"], create_backup(client)["backup"]), [])

    def test_restore_refuses_row_deletes_through_the_private_area(self):
        """Review finding 3: a row inserted above the run log after the backup
        (e.g. a store row added by hand) would be deleted across every column,
        private 当店買取設定 area included.  restore must refuse instead."""
        from pokemon_box.restore import RestoreError
        client = decorated_legacy()
        migrate(client)
        marker = add_private_cells(client)
        document = create_backup(client, now=NOW)
        log = client.grids[LOG_SHEET]
        at = next(n for n, row in enumerate(log) if str(row[0]) == "実行日時")
        client.batch_update([{"insertDimension": {"range": {
            "sheetId": client.ids[LOG_SHEET], "dimension": "ROWS",
            "startIndex": at, "endIndex": at + 1}}}])
        before = private_state(client, marker)
        with self.assertRaises(RestoreError):
            plan_restore(client, document)
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(RestoreError):
            restore(client, document, discard_changes=True, pre_restore_dir=Path(tmp))
        self.assertEqual(private_state(client, marker), before)

    def test_v1_backup_restore_after_private_area_was_added_keeps_it(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)       # before migration and own cells
        document["backup"]["format"] = 1                  # as an old file would be
        for sheet in document["backup"]["sheets"].values():
            for key in ("private_columns", "private_conditional_format_indices"):
                sheet.pop(key)
        text = json.dumps(document["backup"], ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        document["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        migrate(client)
        marker = add_private_cells(client)
        before = private_state(client, marker)
        # migrate() inserted the store rows above the run log after this
        # backup; deleting those whole rows would cut through the private
        # area, so restore refuses (review finding 3) and changes nothing.
        from pokemon_box.restore import RestoreError
        with self.assertRaises(RestoreError) as caught:
            plan_restore(client, document)
        assert_clean(self, str(caught.exception))
        with self.assertRaises(RestoreError):
            restore(client, document)
        self.assertEqual(private_state(client, marker), before)


class BackupTargetTests(unittest.TestCase):
    """Review finding 4: a backup of a temporary verification copy can never
    be restored onto the official sheet (and the ID is stored only hashed)."""

    def test_backup_from_another_spreadsheet_is_refused(self):
        from pokemon_box.restore import RestoreError
        copy = decorated_legacy()
        migrate(copy)
        copy.spreadsheet_id = "TEMPORARYCOPYID123"
        document = create_backup(copy, now=NOW)
        self.assertNotIn("TEMPORARYCOPYID123", json.dumps(document, ensure_ascii=False))
        official = decorated_legacy()
        migrate(official)
        official.spreadsheet_id = "OFFICIALSHEETID456"
        with self.assertRaises(RestoreError):
            plan_restore(official, document)
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(RestoreError):
            restore(official, document, discard_changes=True, pre_restore_dir=Path(tmp))
        copy_again = decorated_legacy()
        migrate(copy_again)
        copy_again.spreadsheet_id = "TEMPORARYCOPYID123"
        self.assertEqual(plan_restore(copy_again, document)["changes"], [])


class WorkflowGuardTests(unittest.TestCase):
    def test_backups_are_checked_before_every_upload(self):
        text = Path(".github/workflows/sheets-test.yml").read_text(encoding="utf-8")
        steps = text.split("\n      - name: ")
        names = [s.splitlines()[0] for s in steps]
        for artifact in ("name: sheets-backup", "name: sheets-pre-restore"):
            upload = next(i for i, s in enumerate(steps) if artifact in s)
            guard = [i for i, s in enumerate(steps[:upload])
                     if "pokemon_box.private_area" in s]
            self.assertTrue(guard, f"no private-area check before {artifact}: {names}")


if __name__ == "__main__":
    unittest.main()


class UnknownHeadingIsPrivateTests(unittest.TestCase):
    """Review 1': a hand-typed or blank heading over own prices is private."""

    def test_unknown_or_blank_heading_columns_are_private(self):
        from pokemon_box.sheet_schema import BOX_SPEC, SHOPS
        order = tuple(s.shop_id for s in SHOPS)
        header = list(BOX_SPEC.headers_for(order, "v2"))
        from pokemon_box.private_area import blank_heading_columns
        for text in ("手入力価格", "", "#手入力"):
            h = list(header)
            h[1] = text
            hidden = (set(private_columns(COMPARISON_SHEET, h, len(h)))
                      | set(blank_heading_columns(COMPARISON_SHEET, h, len(h))))
            self.assertIn(1, hidden, repr(text))
            self.assertNotIn(0, private_columns(COMPARISON_SHEET, h, len(h)))
            self.assertNotIn(3, private_columns(COMPARISON_SHEET, h, len(h)))

    def test_backup_with_hand_typed_heading_drops_its_values(self):
        client = decorated_legacy()
        migrate(client)
        add_private_cells(client)
        client.grids[COMPARISON_SHEET][0][1] = "手入力価格"
        client.grids[COMPARISON_SHEET][0][2] = ""
        document = create_backup(client, now=NOW)
        assert_clean(self, json.dumps(document, ensure_ascii=False))
        self.assertNotIn("987654", json.dumps(document))
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            path = save_backup(document, Path(tmp) / "b.json")
            self.assertEqual(check_backup_file(path), [])

    def test_backup_while_b1_shows_an_error_passes_the_upload_check(self):
        """Review finding 8: a backup taken while the own formula shows #REF!
        must not fail the pre-upload check (and must not leak)."""
        client = decorated_legacy()
        migrate(client)
        add_private_cells(client, own_heading_as_value=False)
        client.grids[COMPARISON_SHEET][0][1] = "#REF!"
        document = create_backup(client, now=NOW)
        assert_clean(self, json.dumps(document, ensure_ascii=False))
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            path = save_backup(document, Path(tmp) / "b.json")
            self.assertEqual(check_backup_file(path), [])


class BlankHeadingRestoreTests(unittest.TestCase):
    """Review minor item (a): with B1 blank, values typed under it are in no
    backup; restore-dry-run shows how many, and restore refuses without
    discard_changes even when nothing else changed."""

    def setup_blank_b1(self):
        client = decorated_legacy()
        migrate(client)
        add_private_cells(client)
        rows = client.grids[COMPARISON_SHEET]
        rows[0][1] = ""  # the own formula/heading in B1 was deleted
        document = create_backup(client, now=NOW)
        return client, document, rows

    def test_dry_run_counts_values_under_a_blank_heading_without_showing_them(self):
        client, document, rows = self.setup_blank_b1()
        filled = sum(1 for row in rows[1:] if row[1] not in ("", None))
        self.assertGreater(filled, 0)
        steps = plan_restore(client, document)
        self.assertEqual(steps["changes"], [])
        self.assertEqual(steps["blank_heading_values"], [
            {"sheet": COMPARISON_SHEET, "column": "B", "filled_cells": filled,
             "action": "空欄で上書き"}])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            _print_restore_plan(steps)
        text = out.getvalue()
        assert_clean(self, text)
        self.assertIn(f'"blank_heading_values_total": {filled}', text)
        self.assertIn("::warning title=復元で消える値::", text)

    def test_restore_refuses_without_discard_and_leaves_the_values(self):
        client, document, rows = self.setup_blank_b1()
        before = [row[1] for row in rows]
        writes = len(client.writes)
        from pokemon_box.restore import RestoreError
        with self.assertRaisesRegex(RestoreError, "under a blank heading would be lost"):
            restore(client, document)
        self.assertEqual([row[1] for row in client.grids[COMPARISON_SHEET]], before)
        self.assertEqual(len(client.writes), writes)

    def test_restore_with_discard_goes_ahead_and_keeps_no_value_anywhere(self):
        client, document, _ = self.setup_blank_b1()
        with tempfile.TemporaryDirectory() as tmp:
            result = restore(client, document, discard_changes=True, pre_restore_dir=Path(tmp))
            for path in Path(tmp).rglob("*"):
                assert_clean(self, path.read_text(encoding="utf-8"))
        self.assertTrue(result["verified"])
        assert_clean(self, json.dumps(result, ensure_ascii=False, default=str))

    def test_no_count_when_the_heading_is_there(self):
        client = decorated_legacy()
        migrate(client)
        add_private_cells(client)
        document = create_backup(client, now=NOW)
        self.assertEqual(plan_restore(client, document)["blank_heading_values"], [])
