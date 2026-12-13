"""Operational safety (2026-12-13): 表示順 fallback, OFF stores, the price cap
on the publish side, count breakdowns, blank rows, history keys and lasting
count-drop alerts."""
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from collectors.common import MAX_PRICE, CollectionResult, raw_from_record
from pokemon_box import history, history_import
from pokemon_box.export import (STOPPED_ISSUE, ShopRun, compare_store_columns,
                                count_breakdown, publish_prices, sort_comparison)
from pokemon_box.models import FetchStatus
from pokemon_box.pipeline import actions_report, log_display_settings, run_all
from pokemon_box.sheet_logging import (CountDropWarning, parse_drop_alerts, read_layout,
                                       update_drop_alerts)
from pokemon_box.sheet_schema import (BOX_SPEC, COMPARISON_COLUMNS, LOG_SHEET, SET_SPEC,
                                      header_index)
from pokemon_box.store_order import apply_display_settings

from test_category_sheets import rows_of, set_rec, workbook as five_sheets
from test_history import FakeHistorySheet, homura_listing_result, run_stores
from test_multi_shop import T1, T2, FakeCollector, cells, master_row, rec, workbook

LOG = LOG_SHEET


def logs(client):
    rows = client.get_values(f"'{LOG}'!A1:F1000")
    start = next(n for n, r in enumerate(rows) if r[:2] == ["実行日時", "店舗"])
    return [(r + [""] * 6)[:6] for r in rows[start + 1:]]


def set_sort(client, value):
    row = client.grids[LOG][0]
    row[row.index("表示順") + 1] = value


def settings_cell(client, label, heading):
    layout = read_layout(client)
    n, row = layout["stores"][label]
    return row[layout["columns"][heading]], n


def set_enabled(client, label, value):
    _, n = settings_cell(client, label, "取得ON/OFF")
    client.grids[LOG][n - 1][1] = value


def result(*records, counts=None, at=T1):
    return CollectionResult(list(records), counts or {"シュリンクあり": len(records),
                                                      "シュリンクなし": 0}, at, {},
                            [raw_from_record(r, r.price) for r in records])


def run(client, results, now=T2, **kwargs):
    fakes = {k: FakeCollector(v) for k, v in results.items()}
    return run_all(client, only=tuple(fakes), factory=lambda s: fakes[s.shop_id],
                   now=lambda: now, **kwargs)


class SortSettingFallbackTests(unittest.TestCase):
    """5-1: an invalid 表示順 (M1) never stops the price update."""

    def setUp(self):
        self.client = workbook(master_row("ブラックボルト", "ブラックボルト"),
                               master_row("ホワイトフレア", "ホワイトフレア"))

    def test_invalid_setting_without_memory_publishes_in_release_date_order(self):
        set_sort(self.client, "高い順")
        out = run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.assertEqual(cells(self.client, "ブラックボルト")["homura_first_price"], 9000)
        self.assertEqual(out["sort"]["order"], "発売日が新しい順")
        warnings = [r for r in logs(self.client) if r[2] == "表示順" and r[3] == "warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("高い順", warnings[0][5])
        self.assertIn("価格は反映済み", warnings[0][5])

    def test_invalid_setting_uses_the_last_valid_setting_from_the_run_log(self):
        set_sort(self.client, "商品名順")
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9100))})
        remembered = [r for r in logs(self.client) if r[2] == "表示順" and r[3] == "info"]
        self.assertEqual([r[5] for r in remembered], ["商品名順"])  # only when first used
        set_sort(self.client, "")
        out = run(self.client, {"homura": result(rec("homura", "ホワイトフレア", "シュリンクあり", 5000))})
        self.assertEqual(out["sort"]["order"], "商品名順")
        self.assertIn("前回の有効な設定「商品名順」", out["sort"]["warning"])
        names = [r[0] for r in self.client.grids["BOX価格比較"][1:]]
        self.assertEqual(names, sorted(names, key=lambda n: n.lower()))
        text, notes, _ = actions_report(out)
        self.assertTrue(any("表示順（M1）が不正" in n for n in notes))

    def test_heading_written_twice_is_also_only_a_warning(self):
        self.client.grids[LOG][0] += ["表示順", "商品名順"]
        out = run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.assertEqual(cells(self.client, "ブラックボルト")["homura_first_price"], 9000)
        self.assertIn("2つ", out["sort"]["warning"])

    def test_sort_only_uses_the_fallback_and_logs_each_sheet(self):
        client = five_sheets()
        set_sort(client, "???")
        result_ = apply_display_settings(client)
        self.assertEqual(set(result_["products"]), {s.sheet for s in (BOX_SPEC, SET_SPEC)} |
                         {"ワンピBOX価格比較"})
        self.assertEqual(log_display_settings(client, result_), 0)
        kinds = [(r[2], r[3]) for r in logs(client)]
        self.assertIn(("表示順", "warning"), kinds)
        self.assertEqual(kinds.count(("商品表示順", "success")), 3)

    def test_sort_only_logs_a_failed_sheet_and_still_sorts_the_others(self):
        client = five_sheets()
        client.grids[SET_SPEC.sheet].append(["unidentified"])  # a row without 商品ID
        result_ = apply_display_settings(client)
        self.assertIn(SET_SPEC.sheet, result_["product_errors"])
        self.assertIn(BOX_SPEC.sheet, result_["products"])
        self.assertEqual(log_display_settings(client, result_), 1)
        self.assertTrue(any(r[2] == "商品表示順" and r[3] == "error" for r in logs(client)))


class OffStoreTests(unittest.TestCase):
    """5-2: a store turned OFF leaves 最高値・中央値 at once."""

    def setUp(self):
        self.client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000)),
                          "masai": result(rec("masai", "ブラックボルト", "シュリンクあり", 12000))},
            now=T1)
        self.assertEqual(cells(self.client, "ブラックボルト")["first_highest"], 12000)

    def homura(self, price=9100, at=T2):
        return result(rec("homura", "ブラックボルト", "シュリンクあり", price, at=at), at=at)

    def test_off_store_price_is_kept_but_marked_stopped_and_not_aggregated(self):
        set_enabled(self.client, "マサイ", "OFF")
        out = run(self.client, {"homura": self.homura()})
        row = cells(self.client, "ブラックボルト")
        self.assertEqual(row["masai_first_price"], 12000)             # column and value kept
        self.assertEqual(row["masai_first_status"], "stale")          # existing yellow style
        self.assertEqual(row["masai_first_issue"], STOPPED_ISSUE)
        self.assertEqual((row["first_highest"], row["first_median"]), (9100, 9100))
        self.assertEqual(out["publish"]["stopped"], 1)
        self.assertIn("参考値", actions_report(out)[0])

    def test_back_on_stays_excluded_until_a_fresh_successful_fetch(self):
        set_enabled(self.client, "マサイ", "OFF")
        run(self.client, {"homura": self.homura()})
        set_enabled(self.client, "マサイ", "ON")
        # ON again, but its list does not show the product: still not current.
        other = rec("masai", "ほかの商品", "シュリンクあり", 3000, at=T2)
        run(self.client, {"homura": self.homura(), "masai": result(other, at=T2)})
        row = cells(self.client, "ブラックボルト")
        self.assertEqual(row["masai_first_status"], "stale")
        self.assertEqual(row["first_highest"], 9100)
        # A failed fetch keeps it out as well.
        failed = CollectionResult([], {}, T2, {"シュリンクあり": "取得失敗", "シュリンクなし": "取得失敗"})
        run(self.client, {"homura": self.homura(), "masai": failed})
        self.assertEqual(cells(self.client, "ブラックボルト")["first_highest"], 9100)
        # A fresh successful price is current again.
        later = T2 + timedelta(hours=3)
        run(self.client, {"homura": self.homura(at=later),
                          "masai": result(rec("masai", "ブラックボルト", "シュリンクあり", 11000,
                                              at=later), at=later)}, now=later)
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_status"], row["first_highest"]), ("success", 11000))

    def test_off_store_outside_only_is_also_set_aside(self):
        set_enabled(self.client, "マサイ", "OFF")
        publish_prices(self.client, [ShopRun("homura", self.homura().records)],
                       disabled={"masai"})
        self.assertEqual(cells(self.client, "ブラックボルト")["first_highest"], 9100)

    def test_off_store_in_a_category_sheet_is_set_aside_too(self):
        client = five_sheets()
        publish_prices(client, [ShopRun("homura", [set_rec("homura", "テラスタルセット", 8000)]),
                                ShopRun("masai", [set_rec("masai", "テラスタルセット", 9000)])],
                       SET_SPEC)
        publish_prices(client, [ShopRun("homura", [set_rec("homura", "テラスタルセット", 8100, T2)])],
                       SET_SPEC, disabled={"masai"})
        rows, idx = rows_of(client, SET_SPEC)
        row = rows["テラスタルセット"]
        self.assertEqual(row[idx["masai_first_price"]], 9000)
        self.assertEqual(row[idx["masai_first_status"]], "stale")
        self.assertEqual(row[idx["first_highest"]], 8100)


    def test_store_with_an_invalid_settings_row_is_set_aside_too(self):
        # 「停止」 is neither ON nor OFF: the store is not collected (設定異常),
        # so its kept price must leave 最高値・中央値 like an OFF store's.
        set_enabled(self.client, "マサイ", "停止")
        fakes = {"homura": FakeCollector(self.homura())}
        out = run_all(self.client, only=("homura", "masai"),
                      factory=lambda s: fakes[s.shop_id], now=lambda: T2)
        self.assertEqual(out["stores"]["マサイ"]["state"], "error")
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["first_highest"], row["first_median"]), (9100, 9100))
        self.assertEqual(row["masai_first_status"], "stale")

class PriceCapTests(unittest.TestCase):
    """5-3: the 10,000,000-yen cap also holds where prices are aggregated."""

    def test_a_success_record_at_the_cap_is_kept_out_of_the_sheet_summary(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        normal = rec("homura", "ブラックボルト", "シュリンクあり", 9000)
        huge = rec("masai", "ブラックボルト", "シュリンクあり", MAX_PRICE)
        report = publish_prices(client, [ShopRun("homura", [normal]), ShopRun("masai", [huge])])
        row = cells(client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), ("", "over_limit"))
        self.assertEqual((row["first_highest"], row["first_median"]), (9000, 9000))
        entry = next(e for e in report["resolution"] if e["shop_id"] == "masai")
        self.assertEqual((entry["compared"], entry["raw_price"]), (False, MAX_PRICE))
        self.assertEqual(report["counts"]["マサイ"]["安全上限除外"], 1)
        self.assertEqual(report["counts"]["マサイ"]["有効価格"], 0)

    def test_an_existing_cell_at_the_cap_never_enters_max_or_median(self):
        headers = BOX_SPEC.headers
        idx = header_index(headers, COMPARISON_COLUMNS)
        row = [""] * len(headers)
        for shop, price in (("homura", 9000), ("masai", MAX_PRICE + 1)):
            row[idx[f"{shop}_first_price"]] = price
            row[idx[f"{shop}_first_status"]] = "success"
            row[idx[f"{shop}_first_raw_condition"]] = "シュリンクあり"
        summary = compare_store_columns(row, headers, "pokemon", "box")
        self.assertEqual((summary["first_highest"], summary["first_median"]), (9000, 9000))

    def test_history_keeps_the_raw_price_but_never_an_adopted_one(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        huge = rec("masai", "ブラックボルト", "シュリンクあり", MAX_PRICE, at=T2)
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"masai": result(huge, at=T2)}, tmp)
            observations, runs = history.load_csv(Path(tmp) / "history")
        self.assertEqual(observations[0]["raw_price"], str(MAX_PRICE))
        self.assertEqual((observations[0]["price"], observations[0]["comparable"]), ("", 0))
        self.assertEqual(runs[0]["valid"], 0)


class CountBreakdownTests(unittest.TestCase):
    """5-4 / H2: fetched, matched, valid and each exclusion are kept apart."""

    def test_breakdown_adds_up_and_valid_counts_only_compared_prices(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"),
                          master_row("ホワイトフレア", "ホワイトフレア"))
        records = [rec("lounge", "ブラックボルト", "シュリンクなし", 8000),
                   rec("lounge", "ホワイトフレア", "シュリンクあり", MAX_PRICE),
                   rec("lounge", "ホワイトフレア", "シュリンクなし", None,
                       status=FetchStatus.UNAVAILABLE),
                   rec("lounge", "知らない商品", "シュリンクあり", 5000),
                   rec("lounge", "ブラックボルト", "開封品", 100)]
        out = run(client, {"lounge": result(*records, counts={"未開封": 5})})
        c = out["publish"]["counts"]["ラウンジ"]
        self.assertEqual(c, {"取得": 5, "照合": 3, "有効価格": 1, "状態不明": 1, "未照合": 1,
                             "安全上限除外": 1, "その他除外": 1})
        self.assertEqual(c["取得"], sum(c[k] for k in ("有効価格", "状態不明", "未照合",
                                                     "安全上限除外", "その他除外")))
        text, _, _ = actions_report(out)
        self.assertIn("| ラウンジ | 成功（success） | 未開封 5 | 1 |", text)
        self.assertIn("| BOX価格比較 | ラウンジ | 5 | 3 | 1 | 1 | 1 | 1 | 1 |", text)
        detail = next(r for r in logs(client) if r[2] == "全件取得")[5]
        self.assertIn("取得 未開封 5件", detail)
        self.assertIn("BOX価格比較: 取得 5、照合 3、有効価格 1、状態不明 1、未照合 1、"
                      "安全上限除外 1、その他除外 1", detail)

    def test_breakdown_of_an_empty_resolution_is_empty(self):
        self.assertEqual(count_breakdown([]), {})


class BlankRowTests(unittest.TestCase):
    """5-5 / H4: rows are keyed by 商品ID; gaps never duplicate or drop one."""

    def setUp(self):
        self.client = workbook(*(master_row(n, n) for n in ("aaa", "bbb", "ccc", "ddd")))
        publish_prices(self.client, [ShopRun("homura", [
            rec("homura", n, "シュリンクあり", p) for n, p in
            (("aaa", 1000), ("bbb", 2000), ("ccc", 3000), ("ddd", 4000))])])
        set_sort(self.client, "最高買取価格が高い順")

    def ids(self):
        grid = self.client.grids["BOX価格比較"]
        idx = header_index(grid[0], COMPARISON_COLUMNS)
        return [(r + [""] * len(grid[0]))[idx["normalized_name"]] for r in grid[1:]]

    def blank_rows(self, *positions):
        grid = self.client.grids["BOX価格比較"]
        for n in sorted(positions):
            grid.insert(n - 1, [""] * len(grid[0]))

    def test_one_blank_row_is_closed_without_a_duplicate(self):
        # Before the fix the reversed order left ddd in two rows.
        self.blank_rows(3)
        sort_comparison(self.client)
        ids = self.ids()
        self.assertEqual([i for i in ids if i], ["ddd", "ccc", "bbb", "aaa"])
        self.assertEqual(ids[:4], ["ddd", "ccc", "bbb", "aaa"])

    def test_several_blank_rows_and_a_new_order(self):
        self.blank_rows(2, 4, 5)
        set_sort(self.client, "商品名順")
        publish_prices(self.client, [ShopRun("homura", [rec("homura", "ddd", "シュリンクあり", 9000),
                                                        rec("homura", "eee", "シュリンクあり", 500)])])
        ids = [i for i in self.ids() if i]
        self.assertEqual(sorted(ids), ["aaa", "bbb", "ccc", "ddd", "eee"])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(self.ids()[:5], ["aaa", "bbb", "ccc", "ddd", "eee"])
        self.assertEqual(cells(self.client, "ddd")["homura_first_price"], 9000)


class HistoryKeyTests(unittest.TestCase):
    """5-6 / H3: (実行ID, 試行番号, 行番号) and never a delete or rewrite."""

    def one(self, run_id, attempt="1", at=T2, price=19400):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result(at, price)}, tmp, run_id, attempt)
            return history.load_csv(Path(tmp) / "history")

    def test_the_same_price_at_another_time_is_a_new_observation(self):
        sheet = FakeHistorySheet()
        history.append(sheet, *self.one("100"), expected_title=sheet.title, month="2026-12")
        later = self.one("101", at=T2 + timedelta(hours=3))
        result = history.append(sheet, *later, expected_title=sheet.title, month="2026-12")
        self.assertEqual((result.appended, result.already_present), (1, 0))
        rows = sheet.rows("観測_")
        self.assertEqual([r["採用価格"] for r in rows], [19400, 19400])

    def test_a_doubled_row_is_reported_and_never_deleted(self):
        sheet = FakeHistorySheet()
        rows = self.one("100")
        history.append(sheet, *rows, expected_title=sheet.title, month="2026-12")
        name = next(n for n in sheet.sheets if n.startswith("観測_"))
        sheet.sheets[name].append(list(sheet.sheets[name][1]))  # e.g. a manual paste
        before = [list(r) for r in sheet.sheets[name]]
        again = history.append(sheet, *rows, expected_title=sheet.title, month="2026-12")
        self.assertEqual(again.appended, 0)
        self.assertTrue(any("2回以上" in w for w in again.warnings))
        self.assertEqual(sheet.sheets[name], before)

    def test_importing_a_run_already_saved_live_appends_nothing(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        sheet = FakeHistorySheet()
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result()}, tmp, "100")
            history.append(sheet, *history.load_csv(Path(tmp) / "history"),
                           expected_title=sheet.title, month="2026-12")
            report = history_import.import_runs([Path(tmp)], Path(tmp, "out"))
            imported = history.load_csv(Path(report["imported"][0]["folder"]))
        result = history.append(sheet, *imported, expected_title=sheet.title, month="2026-12")
        self.assertEqual((result.appended, result.run_rows_appended), (0, 0))
        self.assertEqual(len(sheet.rows("観測_")), 1)

    def test_import_keeps_two_fetches_of_the_same_price_apart(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp, "a"), Path(tmp, "b")
            run_stores(client, {"homura": homura_listing_result()}, a, "100")
            run_stores(client, {"homura": homura_listing_result(T2 + timedelta(hours=3))}, b, "101")
            report = history_import.import_runs([a, b], Path(tmp, "out"))
        self.assertEqual(len(report["imported"]), 2)
        self.assertEqual(report["skipped"], [])


class CountDropAlertTests(unittest.TestCase):
    """5-7 / E3: the alert stays until the counts recover."""

    def setUp(self):
        self.client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        _, n = settings_cell(self.client, "マサイ", "シュリンクあり件数")
        self.client.grids[LOG][n - 1][2:4] = [10, 10]

    def masai(self, first, at):
        return CollectionResult([rec("masai", "ブラックボルト", "シュリンクあり", 20000, at=at)],
                                {"シュリンクあり": first, "シュリンクなし": 10}, at, {})

    def alert(self):
        return settings_cell(self.client, "マサイ", "件数急減警告")[0]

    def test_alert_survives_later_runs_failures_and_shows_recovery(self):
        t = [T2 + timedelta(hours=3 * i) for i in range(5)]
        homura = result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))
        out = run(self.client, {"masai": self.masai(5, t[0]), "homura": homura}, now=t[0])
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")  # others unaffected
        first = self.alert()
        self.assertIn("【発生中】発生 2026-12-11 09:00", first)
        self.assertIn("マサイ/pokemon/box/シュリンクあり: 前回10件、今回5件", first)
        # Next run: the count stays low (no new warning against the new base).
        out = run(self.client, {"masai": self.masai(5, t[1])}, now=t[1])
        self.assertEqual(out["stores"]["マサイ"]["warnings"], [])
        self.assertIn("【発生中】発生 2026-12-11 09:00", self.alert())
        self.assertIn("件数急減（継続中）", actions_report(out)[0])
        # A failed run keeps the alert.
        broken = {"masai": FakeCollector(error=RuntimeError("down"))}
        run_all(self.client, only=("masai",), factory=lambda s: broken[s.shop_id],
                now=lambda: t[2])
        self.assertIn("【発生中】", self.alert())
        # Back within the threshold of the count before the drop: recovered.
        run(self.client, {"masai": self.masai(8, t[3])}, now=t[3])
        text = self.alert()
        self.assertIn("【回復済み】発生 2026-12-11 09:00／回復 2026-12-11 18:00", text)
        self.assertIn("前回10件、今回8件", text)
        self.assertTrue(any(r[2] == "件数急減回復" for r in logs(self.client)))
        # A day later the recovered line is gone.
        run(self.client, {"masai": self.masai(8, t[4] + timedelta(days=1))},
            now=t[4] + timedelta(days=1))
        self.assertEqual(self.alert(), "")

    def test_parse_ignores_other_text_and_keeps_the_first_occurrence(self):
        w = CountDropWarning(("マサイ", "pokemon", "box", "シュリンクあり"), 10, 5, 0.5)
        shown, _ = update_drop_alerts("手書きのメモ", [w], {"シュリンクあり": 5}, 0.3, T2)
        text = "\n".join(a.line for a in shown)
        w2 = CountDropWarning(("マサイ", "pokemon", "box", "シュリンクあり"), 5, 2, 0.6)
        shown, _ = update_drop_alerts(text, [w2], {"シュリンクあり": 2}, 0.3, T2 + timedelta(hours=3))
        (alert,) = parse_drop_alerts("\n".join(a.line for a in shown))
        self.assertEqual((alert.occurred, alert.previous, alert.current), ("2026-12-11 09:00", 10, 2))

    def test_category_scope_recovers_by_its_own_label(self):
        w = CountDropWarning(("北斎", "pokemon", "special_set", "ポケカセット/未開封"), 10, 2, 0.8)
        shown, _ = update_drop_alerts("", [w], {}, 0.3, T2)
        text = shown[0].line
        _, recovered = update_drop_alerts(text, [], {"ポケカセット/未開封": 9}, 0.3,
                                          T2 + timedelta(hours=3))
        self.assertEqual(len(recovered), 1)


class SmallFixTests(unittest.TestCase):
    """E6 / E8 / E11."""

    def test_unknown_category_is_logged_and_box_is_still_published(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        out = run(client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))},
                  categories=("pokemon_set",))
        self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 9000)
        self.assertEqual(out["category_errors"], ["pokemon_set"])
        self.assertTrue(any(r[2] == "カテゴリ指定不正" for r in logs(client)))
        _, notes, failed = actions_report(out)
        self.assertIn("categories:pokemon_set", failed)

    def test_a_note_between_store_rows_and_the_log_never_stops_the_run(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        log_row = read_layout(client)["log_row"]
        client.grids[LOG][log_row - 2] = ["", "", "", "", "", "", "", "", "", "メモ"]
        out = run(client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")
        self.assertTrue(any(r[2] == "設定異常" and f"{log_row - 1}行目" in r[5]
                            for r in logs(client)))

    def test_box_only_run_also_applies_the_order_to_category_sheets(self):
        client = five_sheets()
        publish_prices(client, [ShopRun("homura", [set_rec("homura", "bセット", 8000),
                                                   set_rec("homura", "aセット", 9000)])], SET_SPEC)
        set_sort(client, "商品名順")
        out = run(client, {"homura": result(rec("homura", "メガブレイブ", "シュリンクあり", 7100))})
        self.assertIn(SET_SPEC.sheet, out["product_order"])
        grid = client.grids[SET_SPEC.sheet]
        idx = header_index(grid[0], SET_SPEC.columns)
        self.assertEqual([r[idx["normalized_name"]] for r in grid[1:3]], ["aセット", "bセット"])


if __name__ == "__main__":
    unittest.main()


class DryRunSortSettingTests(unittest.TestCase):
    def test_dry_run_tolerates_an_invalid_sort_setting(self):
        from pokemon_box.dry_run import rehearse
        from test_backup_restore import decorated_legacy
        live = decorated_legacy()
        row = live.grids[LOG][0]
        row[row.index("表示順") + 1] = "誤字"
        homura = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19500)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T1, {})
        report = rehearse(live, enable=(), factory=lambda shop: FakeCollector(homura))
        self.assertIn("M1不正のため代替", report["publish"]["sort_setting"])
        self.assertEqual(live.writes, [])
