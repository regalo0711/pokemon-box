"""Layout v3: the hidden 「店舗・第k・7日前価格」 columns, filled from the price
history at every publish (stage 6).  Synthetic prices only."""
import json
import unittest
from datetime import datetime, timedelta, timezone

from collectors.common import MAX_PRICE
from pokemon_box import history
from pokemon_box.backup import create_backup
from pokemon_box.export import ShopRun, publish_prices, sort_comparison, writable_columns
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.migration_v3 import migrate as migrate_v3, plan as plan_v3, rehearse
from pokemon_box.pipeline import run_all
from pokemon_box.private_area import private_columns
from pokemon_box.restore import plan_restore
from pokemon_box.seven_day import (GROUP_LABELS, ReadOnlyClient, SevenDayError, SevenDayLookup,
                                   SevenDayRead, months_for, read_prices, reader_from_env, window)
from pokemon_box.sheet_logging import _log_header_row
from pokemon_box.sheet_schema import (BOX_SPEC, LOG_SHEET, ONE_PIECE_SPEC, SET_SPEC, SPECS,
                                      seven_day_key)
from pokemon_box.shops import SHOPS

from test_multi_shop import FakeCollector, master_row, rec, workbook
from test_store_order import five_sheets
from test_v2_layout import with_formulas

JST = timezone(timedelta(hours=9))
AT = datetime(2026, 12, 18, 12, 0, tzinfo=JST)          # publish time T
T7 = AT - timedelta(days=7)                             # 2026-12-11 12:00 JST
CONFIG = json.dumps({"2026下期": "H" * 30, "2027上期": "J" * 30})
PID = "homura-0123456789abcdef"


# --- a synthetic history file --------------------------------------------------
def obs(at, *, run="100", attempt=1, store="homura", pid=PID, group="シュリンクあり",
        price=12000, status="取得成功", match="完全一致（正規化名）", comparable=1, seq=1):
    row = {k: "" for k, _ in history.OBS_COLUMNS}
    row.update(run_id=run, run_attempt=attempt, seq=seq, source_kind=history.LIVE,
               observed_at=at.astimezone(JST).isoformat(timespec="seconds"),
               store_id=store, store_name=store, product_id=pid, product_name="x",
               raw_name="x", category="対象BOX", raw_condition="c", group=group,
               raw_price=price, price=price, status=status, match=match,
               comparable=comparable, source_url="https://example.invalid/")
    return [row[k] for k, _ in history.OBS_COLUMNS]


def run_row(run="100", attempt=1, store="homura", mode="publish"):
    row = {k: "" for k, _ in history.RUN_COLUMNS}
    row.update(run_id=run, run_attempt=attempt, store_id=store, store_name=store,
               source_kind=history.LIVE, mode=mode)
    return [row[k] for k, _ in history.RUN_COLUMNS]


def history_file(period, months: dict):
    """months: {"2026-12": (observation rows, run rows)}."""
    sheets = {}
    for month, (observations, runs) in months.items():
        sheets[f"{history.OBS_PREFIX}{month}"] = [history.OBS_HEADER[:], *observations]
        sheets[f"{history.RUN_PREFIX}{month}"] = [history.RUN_HEADER[:], *runs]
    client = Counting(sheets)
    client.title = f"{history.TITLE_PREFIX}{period}"
    return client


class Counting(MemorySheets):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read_requests = 0
        self.ranges = []

    def metadata(self):
        self.read_requests += 1
        return super().metadata()

    def batch_get_values(self, ranges, render="UNFORMATTED_VALUE"):
        self.read_requests += 1
        self.ranges += list(ranges)
        return super().batch_get_values(ranges, render)


def read(files: dict, at=AT):
    """files: {spreadsheet id: client}."""
    return read_prices(CONFIG, official_id="O" * 30, at=at, client_for=lambda i: files[i])


def one_file(observations, runs=None):
    runs = runs if runs is not None else [run_row()]
    return {"H" * 30: history_file("2026下期", {"2026-12": (observations, runs)})}


KEY = (PID, "homura", "シュリンクあり")


class HeadingTests(unittest.TestCase):
    def test_exact_headings_appended_after_every_existing_column(self):
        self.assertEqual(list(BOX_SPEC.seven_day_columns.values())[:4],
                         ["ホムラ・第1・7日前価格", "ホムラ・第2・7日前価格",
                          "北斎・第1・7日前価格", "北斎・第2・7日前価格"])
        self.assertEqual(list(SET_SPEC.seven_day_columns.values())[:2],
                         ["ホムラ・第1・7日前価格", "北斎・第1・7日前価格"])
        for spec in SPECS:
            n = len(SHOPS) * len(spec.prefixes)
            self.assertEqual(len(spec.seven_day_columns), n)
            self.assertEqual(spec.headers_v3[:len(spec.headers)], spec.headers)  # nothing moves
            self.assertEqual(spec.headers_v3[len(spec.headers):],
                             [f"{s.label}・{o}・7日前価格" for s in SHOPS for _, o, _ in spec.groups])
            # Numbered like the 「・第k取得状態」 columns of the same group.
            for shop in SHOPS:
                for prefix, ordinal, _ in spec.groups:
                    self.assertIn(f"{shop.label}・{ordinal}取得状態", spec.headers)
            self.assertEqual(spec.layout_of(spec.headers_v3)[0], "v3")
            self.assertEqual(spec.layout_of(spec.headers)[0], "v2")
            order = tuple(reversed([s.shop_id for s in SHOPS]))
            self.assertEqual(spec.layout_of(spec.headers_for(order, "v3")), ("v3", order))
            # GitHub-written, never private, and not 当店買取.
            header = spec.headers_v3
            self.assertTrue(all(writable_columns(header, spec)[len(spec.headers):]))
            self.assertFalse(set(private_columns(spec.sheet, header))
                             & set(range(len(spec.headers), len(header))))

    def test_history_group_labels_are_the_sheet_conditions(self):
        for spec in SPECS:
            self.assertEqual([GROUP_LABELS[spec.key][p] for p in spec.prefixes],
                             list(spec.own_labels))


class SelectionTests(unittest.TestCase):
    def test_window_is_the_24_hours_before_t_minus_7_days(self):
        self.assertEqual(window(AT), (T7 - timedelta(hours=24), T7))
        self.assertEqual(months_for(AT), ["2026-12"])

    def test_window_bounds_are_inclusive_and_nothing_outside_is_used(self):
        start = T7 - timedelta(hours=24)
        for at, used in ((T7, True), (start, True), (T7 + timedelta(seconds=1), False),
                         (start - timedelta(seconds=1), False)):
            got = read(one_file([obs(at)])).prices
            self.assertEqual(KEY in got, used, at)

    def test_latest_observation_in_the_window_wins(self):
        rows = [obs(T7 - timedelta(hours=20), price=11000, seq=1),
                obs(T7 - timedelta(hours=2), price=11500, run="101", seq=1),
                obs(T7 - timedelta(hours=10), price=10000, run="102", seq=1)]
        runs = [run_row("100"), run_row("101"), run_row("102")]
        self.assertEqual(read(one_file(rows, runs)).prices[KEY], 11500)

    def test_unusable_observations_are_never_picked(self):
        at = T7 - timedelta(hours=1)
        bad = {
            "error": obs(at, status=history.STATUS_LABELS["error"]),
            "unavailable": obs(at, status=history.STATUS_LABELS["unavailable"], price=""),
            "not comparable": obs(at, comparable=0),
            "unmatched": obs(at, match="未照合", pid=""),
            "ambiguous": obs(at, match="曖昧"),
            "zero": obs(at, price=0),
            "over cap": obs(at, price=MAX_PRICE),
            "other group": obs(at, group="シュリンクなし"),
            "other store": obs(at, store="masai"),
        }
        for name, row in bad.items():
            self.assertNotIn(KEY, read(one_file([row])).prices, name)

    def test_only_published_runs_count(self):
        at = T7 - timedelta(hours=1)
        for mode in ("dry-run", "publish-failed", "local-read-only", "collector-cli", ""):
            got = read(one_file([obs(at)], [run_row(mode=mode)])).prices
            self.assertNotIn(KEY, got, mode)
        # A local run ID is never 本番反映, whatever its mode says.
        got = read(one_file([obs(at, run="local-20261211")],
                            [run_row(run="local-20261211")])).prices
        self.assertNotIn(KEY, got)
        # The run row of another store or attempt does not count.
        got = read(one_file([obs(at)], [run_row(store="masai"), run_row(attempt=2)])).prices
        self.assertNotIn(KEY, got)
        # An older published run is used instead of a newer dry run.
        rows = [obs(at - timedelta(hours=5), price=9000, run="100"),
                obs(at, price=9900, run="200")]
        got = read(one_file(rows, [run_row("100"), run_row("200", mode="dry-run")])).prices
        self.assertEqual(got[KEY], 9000)

    def test_three_reads_and_only_the_needed_columns_and_rows(self):
        filler = [obs(T7 - timedelta(days=5), seq=n, pid=f"p{n}") for n in range(500)]
        rows = filler + [obs(T7 - timedelta(hours=3), price=12345, seq=501)]
        files = one_file(rows)
        got = read(files)
        self.assertEqual(got.prices[KEY], 12345)
        self.assertEqual(got.requests, 3)
        self.assertEqual(files["H" * 30].read_requests, 3)
        slices = files["H" * 30].ranges[4:]  # after the headings, times and run rows
        self.assertTrue(slices)
        for r in slices:  # only the row in the window, never 原価格 / 掲載名 / URL
            self.assertRegex(r, r"!([A-Z]+)502:\1502$|!([A-Z]+)502:([A-Z]+)502$")
            self.assertNotIn("!P", r)
            self.assertNotIn("!U", r)

    def test_month_boundary_in_one_file_and_half_year_boundary_in_two(self):
        at = datetime(2026, 12, 8, 9, 0, tzinfo=JST)    # window 11-30 09:00 .. 12-01 09:00
        self.assertEqual(months_for(at), ["2026-11", "2026-12"])
        nov = obs(datetime(2026, 11, 30, 20, 0, tzinfo=JST), price=8000)
        dec = obs(datetime(2026, 12, 1, 8, 0, tzinfo=JST), price=8100, run="101",
                  store="masai")
        files = {"H" * 30: history_file("2026下期", {"2026-11": ([nov], [run_row()]),
                                                      "2026-12": ([dec], [run_row("101", store="masai")])})}
        got = read(files, at)
        self.assertEqual(got.prices, {KEY: 8000, (PID, "masai", "シュリンクあり"): 8100})
        self.assertEqual(got.requests, 3)

        at = datetime(2027, 1, 8, 9, 0, tzinfo=JST)     # window 12-31 09:00 .. 01-01 09:00
        old = obs(datetime(2026, 12, 31, 21, 0, tzinfo=JST), price=7000)
        new = obs(datetime(2027, 1, 1, 6, 0, tzinfo=JST), price=7100, run="300")
        files = {"H" * 30: history_file("2026下期", {"2026-12": ([old], [run_row()])}),
                 "J" * 30: history_file("2027上期", {"2027-01": ([new], [run_row("300")])})}
        got = read(files, at)
        self.assertEqual(got.prices[KEY], 7100)               # the later one, other file
        self.assertEqual(got.requests, 6)                      # 3 per file
        self.assertEqual(got.files, ["BOX買取価格履歴_2026下期", "BOX買取価格履歴_2027上期"])

    def test_missing_history_and_wrong_files_raise(self):
        with self.assertRaises(SevenDayError):
            read_prices("", official_id="O" * 30, at=AT, client_for=lambda i: None)
        files = one_file([obs(T7)])
        files["H" * 30].title = "別のファイル"
        with self.assertRaises(SevenDayError):
            read(files)
        files = one_file([obs(T7)])
        files["H" * 30].grids["観測_2026-12"][0][4] = "時刻"
        with self.assertRaises(SevenDayError):
            read(files)

    def test_no_month_sheet_yet_means_no_data(self):
        files = {"H" * 30: history_file("2026下期", {"2026-10": ([obs(T7)], [run_row()])})}
        got = read(files)
        self.assertEqual(got.prices, {})

    def test_the_history_client_is_read_only(self):
        client = ReadOnlyClient(history_file("2026下期", {}))
        for name in ("batch_update_values", "update_values", "append_values", "batch_update"):
            self.assertFalse(hasattr(client, name), name)

    def test_reader_reads_the_read_only_setting_first(self):
        self.assertIsNone(reader_from_env({}, official_id="O" * 30, token="t"))
        self.assertIsNotNone(reader_from_env({"HISTORY_READ_SPREADSHEETS": CONFIG,
                                              "HISTORY_SPREADSHEETS": ""},
                                             official_id="O" * 30, token="t"))

    def test_workflow_reads_the_history_on_a_copy_but_never_appends(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/sheets-test.yml").read_text()
        self.assertIn("HISTORY_READ_SPREADSHEETS: ${{ vars.HISTORY_SPREADSHEETS }}", text)
        self.assertIn("HISTORY_SPREADSHEETS: ${{ inputs.test_spreadsheet_id == '' && "
                      "vars.HISTORY_SPREADSHEETS || '' }}", text)


# --- publishing ----------------------------------------------------------------
def v3_workbook(*masters):
    client = workbook(*masters)
    client.grids[BOX_SPEC.sheet][0] = BOX_SPEC.headers_v3[:]
    client.column_counts[BOX_SPEC.sheet] = len(BOX_SPEC.headers_v3)
    return client


def seven(client, display):
    rows = client.grids[BOX_SPEC.sheet]
    header = [str(h) for h in rows[0]]
    for row in rows[1:]:
        if row and row[header.index("商品名")] == display:
            row = row + [""] * len(header)
            return {k: row[header.index(h)] for k, h in BOX_SPEC.seven_day_columns.items()}
    raise KeyError(display)


def fixed_reader(prices, calls=None):
    def reader(at):
        if calls is not None:
            calls.append(at)
        return SevenDayRead(prices, requests=3)
    return reader


def failing_reader(at):
    raise RuntimeError("history unreachable")


class PublishTests(unittest.TestCase):
    def setUp(self):
        from pokemon_box.export import product_id
        self.pid = product_id("pokemon", "box", "ブラックボルト")
        self.runs = [ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000)])]

    def count_writes(self, client):
        calls = []
        original = client.batch_update_values

        def wrapped(data, input_option="RAW"):
            calls.append(len(data))
            return original(data, input_option)
        client.batch_update_values = wrapped
        return calls

    def test_v3_cells_are_written_in_the_same_single_write(self):
        client = v3_workbook(master_row("ブラックボルト", "ブラックボルト"))
        writes = self.count_writes(client)
        lookup = SevenDayLookup(fixed_reader({(self.pid, "masai", "シュリンクあり"): 18000,
                                              (self.pid, "homura", "シュリンクなし"): 15000}), AT)
        result = publish_prices(client, self.runs, seven_day=lookup)
        got = seven(client, "ブラックボルト")
        self.assertEqual(got[seven_day_key("masai", "first")], 18000)
        self.assertEqual(got[seven_day_key("homura", "second")], 15000)
        self.assertEqual(got[seven_day_key("homura", "first")], "")    # データなし, never 0
        self.assertEqual(result["seven_day"], {"filled": 2, "blank": 12})
        self.assertEqual(len(writes), 1)  # one values:batchUpdate (no sort move needed)

        v2 = workbook(master_row("ブラックボルト", "ブラックボルト"))
        v2_writes = self.count_writes(v2)
        publish_prices(v2, self.runs)
        self.assertEqual(len(writes), len(v2_writes))

    def test_v2_sheet_publishes_as_before_and_never_reads_the_history(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        calls = []
        lookup = SevenDayLookup(fixed_reader({}, calls), AT)
        result = publish_prices(client, self.runs, seven_day=lookup)
        self.assertEqual(calls, [])
        self.assertEqual(result["seven_day"], {})
        self.assertEqual(len(client.grids[BOX_SPEC.sheet][0]), len(BOX_SPEC.headers))
        self.assertEqual(lookup.as_dict()["state"], "not-needed")

    def test_failed_lookup_blanks_old_values_and_still_publishes(self):
        client = v3_workbook(master_row("ブラックボルト", "ブラックボルト"))
        publish_prices(client, self.runs, seven_day=SevenDayLookup(
            fixed_reader({(self.pid, "homura", "シュリンクあり"): 18000}), AT))
        self.assertEqual(seven(client, "ブラックボルト")[seven_day_key("homura", "first")], 18000)
        lookup = SevenDayLookup(failing_reader, AT + timedelta(hours=3))
        result = publish_prices(client, self.runs, seven_day=lookup)
        self.assertEqual(set(seven(client, "ブラックボルト").values()), {""})  # no stale number
        self.assertIn("読めませんでした", result["seven_day"]["warning"])
        self.assertNotIn("18000", result["seven_day"]["warning"])
        self.assertEqual(lookup.as_dict()["state"], "error")
        from test_multi_shop import cells
        self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19000)

    def test_without_a_lookup_a_v3_sheet_gets_blank_cells_and_a_warning(self):
        client = v3_workbook(master_row("ブラックボルト", "ブラックボルト"))
        result = publish_prices(client, self.runs)
        self.assertEqual(set(seven(client, "ブラックボルト").values()), {""})
        self.assertIn("warning", result["seven_day"])

    def test_values_move_with_their_rows_when_sorted(self):
        client = v3_workbook(master_row("ブラックボルト", "ブラックボルト"),
                             master_row("アビスアイ", "アビスアイ"))
        from pokemon_box.export import product_id
        other = product_id("pokemon", "box", "アビスアイ")
        runs = [ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000),
                                   rec("homura", "アビスアイ", "シュリンクあり", 9000)])]
        lookup = SevenDayLookup(fixed_reader({(self.pid, "homura", "シュリンクあり"): 18000,
                                              (other, "homura", "シュリンクあり"): 8000}), AT)
        publish_prices(client, runs, seven_day=lookup)
        row = client.grids[LOG_SHEET][0]
        row[row.index("表示順") + 1] = "商品名順"
        sort_comparison(client)
        self.assertEqual(seven(client, "ブラックボルト")[seven_day_key("homura", "first")], 18000)
        self.assertEqual(seven(client, "アビスアイ")[seven_day_key("homura", "first")], 8000)

    def test_run_all_reads_once_and_logs_a_failure_as_a_warning(self):
        client = v3_workbook(master_row("ブラックボルト", "ブラックボルト"))
        from collectors.common import CollectionResult
        T = AT.astimezone(timezone.utc)
        result = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000, at=T)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T, {})
        calls = []

        def reader(at):
            calls.append(at)
            raise RuntimeError("history unreachable")
        out = run_all(client, only=("homura",), factory=lambda shop: FakeCollector(result),
                      now=lambda: T, seven_day_reader=reader)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], T)
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")
        self.assertEqual(out["seven_day"]["state"], "error")
        rows = client.grids[LOG_SHEET]
        logs = [r for r in rows[_log_header_row(rows):] if len(r) > 3]
        self.assertTrue(any(r[2] == "7日前価格" and r[3] == "warning" for r in logs))

    def test_run_all_with_history_fills_the_cells(self):
        client = v3_workbook(master_row("ブラックボルト", "ブラックボルト"))
        from collectors.common import CollectionResult
        T = AT.astimezone(timezone.utc)
        result = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000, at=T)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T, {})
        files = one_file([obs(T7 - timedelta(hours=2), pid=self.pid, price=18500)])
        out = run_all(client, only=("homura",), factory=lambda shop: FakeCollector(result),
                      now=lambda: T, seven_day_reader=lambda at: read(files, at))
        self.assertEqual(seven(client, "ブラックボルト")[seven_day_key("homura", "first")], 18500)
        self.assertEqual(out["seven_day"]["requests"], 3)
        rows = client.grids[LOG_SHEET]
        self.assertFalse(any(len(r) > 2 and r[2] == "7日前価格" for r in rows))


# --- migrate-v3 ------------------------------------------------------------------
class MigrationV3Tests(unittest.TestCase):
    def test_migrate_appends_hidden_empty_columns_and_is_idempotent(self):
        client = with_formulas(five_sheets())
        before = {spec.sheet: [list(r) for r in client.grids[spec.sheet]] for spec in SPECS}
        rules = {spec.sheet: len(client.meta[spec.sheet]["rules"]) for spec in SPECS}
        # An input rule on the last column must not be copied into the new ones.
        last = client.column_counts[BOX_SPEC.sheet] - 1
        client.meta[BOX_SPEC.sheet]["validation"][(1, last)] = {"condition": {"type": "BOOLEAN"}}
        steps = plan_v3(client)
        self.assertEqual(sorted(steps["changes"]), sorted(s.sheet for s in SPECS))
        migrate_v3(client)
        for spec in SPECS:
            grid = client.grids[spec.sheet]
            self.assertEqual(spec.layout_of(grid[0])[0], "v3")
            width = len(spec.headers)
            self.assertEqual(client.column_counts[spec.sheet], len(spec.headers_v3))
            for r, (old, new) in enumerate(zip(before[spec.sheet], grid)):
                self.assertEqual(new[:width], (old + [""] * width)[:width], (spec.sheet, r))
                self.assertTrue(all(v == "" for v in new[width:]) or r == 0)
            hidden = client.meta[spec.sheet]["hidden_columns"]
            self.assertTrue(set(range(width, len(spec.headers_v3))) <= hidden)
            self.assertEqual(len(client.meta[spec.sheet]["rules"]), rules[spec.sheet])
            self.assertFalse(any(c >= width for (_, c) in client.meta[spec.sheet]["validation"]))
        self.assertEqual(client.spill_collisions, [])
        self.assertEqual(plan_v3(client)["changes"], [])
        writes = len(client.writes), len(client.requests)
        self.assertEqual(migrate_v3(client)["changes"], [])
        self.assertEqual((len(client.writes), len(client.requests)), writes)

    def test_operator_highlight_rules_are_known_and_kept(self):
        """The 最高値 highlight the operator put on the temporary copy (named
        block + store ON) is a known rule: never a reason to stop."""
        from pokemon_box.migration_v2 import MAX_HIGHLIGHT_FORMAT, _known_rules
        from pokemon_box.sheet_schema import column_letter, shop_key
        from pokemon_box.store_order import _check_formats
        client = five_sheets()
        blocks = {BOX_SPEC.sheet: ("BOX1", "BOX2"), SET_SPEC.sheet: ("SET",),
                  ONE_PIECE_SPEC.sheet: ("OP1", "OP2")}
        for spec in SPECS:
            header = [str(h) for h in client.grids[spec.sheet][0]]
            rules = client.meta[spec.sheet]["rules"]
            rules[:] = [r for r in rules if "ISNUMBER" not in
                        r["booleanRule"]["condition"]["values"][0]["userEnteredValue"]]
            for shop in SHOPS:
                for prefix, block in zip(spec.prefixes, blocks[spec.sheet]):
                    col = lambda f: header.index(spec.columns[shop_key(shop.shop_id, prefix, f)])
                    p, st, iss = col("price"), column_letter(col("status")), column_letter(col("issue"))
                    price = column_letter(p)
                    formula = (f'=AND(ISNUMBER({price}2), {price}2=INDEX(INDIRECT("当店_内訳_{block}"),'
                               f'ROW()-1,2), ${st}2="success", ${iss}2="", COUNTIFS(INDIRECT('
                               f'"当店_店舗名"),"{shop.label}",INDIRECT("当店_店舗ONOFF"),"ON")>0)')
                    rules.append({"ranges": [{"sheetId": client.ids[spec.sheet], "startRowIndex": 1,
                                              "endRowIndex": 1000, "startColumnIndex": p,
                                              "endColumnIndex": p + 1}],
                                  "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [
                                      {"userEnteredValue": formula}]}, "format": MAX_HIGHLIGHT_FORMAT}})
        self.assertEqual(sum(1 for s in SPECS for r in client.meta[s.sheet]["rules"]
                             if "当店_内訳_" in str(r)), 35)  # as on the temporary copy
        before = {s.sheet: [dict(r) for r in client.meta[s.sheet]["rules"]] for s in SPECS}
        for spec in SPECS:
            structure = client.get_structure([spec.sheet])["sheets"][0]
            self.assertEqual(len(_known_rules(structure, spec.sheet)), len(before[spec.sheet]))
        bad = dict(before[BOX_SPEC.sheet][-1])
        bad["booleanRule"] = {"condition": {"type": "CUSTOM_FORMULA", "values": [{
            "userEnteredValue": before[BOX_SPEC.sheet][-1]["booleanRule"]["condition"]["values"][0]
            ["userEnteredValue"].replace("当店_内訳_BOX", "当店_内訳_XX")}]}}
        with self.assertRaises(ValueError):
            _known_rules({"conditionalFormats": [bad]}, BOX_SPEC.sheet)
        migrate_v3(client)
        for spec in SPECS:
            self.assertEqual(client.meta[spec.sheet]["rules"], before[spec.sheet])
            header = [str(h) for h in client.grids[spec.sheet][0]]
            self.assertEqual(_check_formats(client, spec, header), [])
        self.assertEqual(plan_v3(client)["changes"], [])

    def test_v1_and_unknown_layouts_are_refused(self):
        from test_multi_shop import legacy_workbook
        from pokemon_box.migration import migrate
        client = legacy_workbook()
        migrate(client, enable_stores=("masai",))
        with self.assertRaises(ValueError):
            plan_v3(client)
        client = five_sheets()
        client.grids[BOX_SPEC.sheet][0][-1] = "手入力の見出し"
        with self.assertRaises(ValueError):
            plan_v3(client)

    def test_dry_run_rehearses_in_memory_only(self):
        client = five_sheets()
        before = len(client.writes), len(client.requests)
        result = rehearse(client)
        self.assertEqual((len(client.writes), len(client.requests)), before)
        self.assertEqual(result["official_sheet_writes"], 0)
        self.assertEqual(result["second_run_changes"], [])
        self.assertEqual(result["after"][BOX_SPEC.sheet]["layout"], "v3")
        self.assertEqual(result["new_headings"][BOX_SPEC.sheet][0], "ホムラ・第1・7日前価格")

    def test_after_migration_publish_and_store_order_work(self):
        client = five_sheets()
        migrate_v3(client)
        from test_category_sheets import set_rec
        lookup = SevenDayLookup(fixed_reader({}), AT)
        publish_prices(client, [ShopRun("homura", [set_rec("homura", "スペシャルBOX ヒロシマ", 9100)])],
                       SET_SPEC, seven_day=lookup)
        from pokemon_box.store_order import apply_store_order
        order = tuple(reversed([s.shop_id for s in SHOPS]))
        apply_store_order(client, ONE_PIECE_SPEC, order)
        self.assertEqual(ONE_PIECE_SPEC.layout_of(client.grids[ONE_PIECE_SPEC.sheet][0]),
                         ("v3", order))

    def test_backup_keeps_the_new_columns_and_a_v2_backup_restore_refuses(self):
        client = five_sheets()
        v2_backup = create_backup(client)
        migrate_v3(client)
        v3_backup = create_backup(client)["backup"]["sheets"][BOX_SPEC.sheet]
        header = v3_backup["values"][0]
        self.assertFalse(set(v3_backup["private_columns"])
                         & set(range(len(BOX_SPEC.headers), len(header))))
        # Put a 7-day value in, as a publish would.
        grid = client.grids[SET_SPEC.sheet]
        grid[1] += [""] * (len(grid[0]) - len(grid[1]))
        grid[1][len(SET_SPEC.headers)] = 9000
        steps = plan_restore(client, v2_backup)
        self.assertIn(SET_SPEC.sheet, steps["delete_columns"])
        self.assertEqual(len(steps["delete_columns"][BOX_SPEC.sheet]),
                         len(BOX_SPEC.seven_day_columns))
        self.assertTrue(steps["changes"])  # the value: restore needs discard_changes
        self.assertTrue(all(c["heading"] in SET_SPEC.seven_day_columns.values()
                            for c in steps["changes"]))
        self.assertGreater(steps["migration_cells"], 0)  # the headings themselves


if __name__ == "__main__":
    unittest.main()
