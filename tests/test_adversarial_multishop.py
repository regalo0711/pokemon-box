"""Adversarial review tests for the multi-store work (Agent D).

Tests whose docstring says "Regression" reproduce bugs found in review and now fixed; each has a
docstring with the failing input and the observed vs expected outcome.
"""
import random
import unittest
from datetime import datetime, timezone

from collectors.common import CollectionResult
from collectors.lounge import LoungeCollector, _price
from collectors.masai import _status as masai_status
from pokemon_box.export import ShopRun, product_id, publish_prices
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.migration import LEGACY_COMPARISON_HEADERS, migrate
from pokemon_box.models import FetchStatus, make_record
from pokemon_box.normalize import match_key
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_logging import LAST_ROW, TRIM_ROOM, append_run_log, read_layout
from pokemon_box.sheet_schema import (COMPARISON_COLUMNS, COMPARISON_HEADERS,
                                      LEGACY_SETTINGS_HEADERS, LOG_HEADERS,
                                      MASTER_HEADERS, SETTINGS_HEADERS, header_index)
from pokemon_box.shops import SHOPS

# Stores ON in the official sheet (北斎 and the SNS stores stay OFF).
LIVE_SHOPS = ("homura", "masai", "lounge")

T1 = datetime(2026, 12, 10, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 11, tzinfo=timezone.utc)
T3 = datetime(2026, 12, 12, tzinfo=timezone.utc)


def rec(shop, name, cond, price, *, raw=None, at=T1, status=FetchStatus.SUCCESS):
    return make_record(shop_id=shop, raw_name=raw or name, product_name=name,
                       game_type="pokemon", product_type="box", raw_condition=cond,
                       price=price, fetched_at=at, source_url=f"https://{shop}.example/",
                       status=status)


def master_row(display, normalized, alias="", official=""):
    return [display, "ポケカBOX", 45000, alias, "確定", "調査済み",
            product_id("pokemon", "box", normalized), normalized, "pokemon", "box",
            "https://example.com/src", official]


def workbook(*masters, header=None):
    settings = [SETTINGS_HEADERS + ["", "表示順", "発売日が新しい順"]]
    for shop in SHOPS:
        settings.append([shop.label, "ON" if shop.shop_id in LIVE_SHOPS else "OFF", "", "", "", "",
                         0.3, "", "", ""])
    settings += [[], [], LOG_HEADERS[:]]
    return MemorySheets({"BOX価格比較": [list(header or COMPARISON_HEADERS)],
                         "商品マスタ": [MASTER_HEADERS[:], *[list(m) for m in masters]],
                         "設定・ログ": settings})


def cells(client, display):
    rows = client.grids["BOX価格比較"]
    ix = header_index(rows[0], COMPARISON_COLUMNS)
    for row in rows[1:]:
        if row[ix["display_name"]] == display:
            row = row + [""] * len(rows[0])
            return {key: row[i] for key, i in ix.items()}
    raise KeyError(display)


def by_heading(client):
    rows = client.grids["BOX価格比較"]
    header = rows[0]
    pid = header.index("商品ID")
    out = {}
    for row in rows[1:]:
        row = row + [""] * len(header)
        out[row[pid]] = {h: row[i] for i, h in enumerate(header)}
    return out


class Fake:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    def collect_with_report(self):
        if self.error:
            raise self.error
        return self.result


BB = master_row("ブラックボルト", "ブラックボルト",
                official="ポケモンカードゲーム スカーレット&バイオレット 拡張パック「ブラックボルト」")
BB_DX = master_row("ブラックボルトDX", "ブラックボルトdx",
                   official="ポケモンカードゲーム スカーレット&バイオレット 拡張パックデラックス「ブラックボルト」")
KOKUEN = master_row("黒炎の支配者", "黒炎の支配者")


# ---------------------------------------------------------------- matching
class MatchKeyAdversarialTests(unittest.TestCase):
    def test_pack_quantity_and_ex_words_stay_distinct(self):
        base = match_key("黒炎の支配者")
        for title in ("黒炎の支配者 1パック", "黒炎の支配者ex", "黒炎の支配者 カートン"):
            self.assertNotEqual(match_key(title), base, title)

    def test_dx_marker_before_quote_is_not_dropped(self):
        """Regression (fixed 2026-12-10) for normalize.py:49-53: text before 「 is discarded; only the word
        デラックス is rescued.  match_key('拡張パックDX「ブラックボルト」') ==
        'ブラックボルト' (the regular BOX key); expected a DX key."""
        self.assertNotEqual(match_key("拡張パックDX「ブラックボルト」"), match_key("ブラックボルト"))

    def test_bracketed_carton_case_set_is_not_collapsed_to_box(self):
        """Regression (fixed 2026-12-10) for normalize.py:56-57: every bracketed segment without 'dx' is
        dropped, so '黒炎の支配者（1カートン）', '黒炎の支配者 (2BOXセット)',
        '黒炎の支配者【ケース】' and 'カートン「黒炎の支配者」' (prefix drop) all
        give '黒炎の支配者' — the BOX key.  Expected: distinct keys."""
        base = match_key("黒炎の支配者")
        for title in ("黒炎の支配者（1カートン）", "黒炎の支配者 (2BOXセット)",
                      "黒炎の支配者【ケース】", "カートン「黒炎の支配者」"):
            self.assertNotEqual(match_key(title), base, title)


class FuzzyMergeEndToEndTests(unittest.TestCase):

    def test_dx_listing_never_lands_in_regular_box_row(self):
        """Regression (fixed 2026-12-10) for (export._resolve_records via match_key): a masai record named
        '拡張パックdx「ブラックボルト」' with price 30000 is fuzzy-matched to the
        regular ブラックボルト row (masai_first_price=30000) although a DX row
        exists.  Expected: regular row untouched (DX row or unmatched)."""
        client = workbook(BB, BB_DX)
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "拡張パックdx「ブラックボルト」", "シュリンクあり", 30000)])])
        self.assertEqual(cells(client, "ブラックボルトDX")["masai_first_price"], 30000)
        try:
            regular = cells(client, "ブラックボルト")["masai_first_price"]
        except KeyError:
            regular = ""
        self.assertEqual(regular, "")

    def test_lounge_case_listing_never_becomes_box_price(self):
        """Regression (fixed 2026-12-10) for collectors/lounge.py:48 + normalize.py:56: a lounge card
        productFormat=BOX named '黒炎の支配者（1ケース） ※シュリンクなし' passes
        _EXCLUDED_NAME (only カートン/未開封パック/(Nパック)), then match_key drops
        '(1ケース)' and the case price 180000 is published as the BOX's
        lounge_second_price.  Expected: excluded (masai excludes ケース/セット)."""
        client = workbook(KOKUEN)
        record = LoungeCollector()._record(
            {"publicId": "abcdefghij12", "productName": "黒炎の支配者（1ケース） ※シュリンクなし",
             "grades": [{"grade": "未開封", "buyPrice": 180000}],
             "brand": "POKEMON", "productFormat": "BOX"}, T1, set(), set())
        if record is not None:
            publish_prices(client, [ShopRun("lounge", [record])])
        rows = client.grids["BOX価格比較"]
        prices = [cells(client, "黒炎の支配者")["lounge_second_price"]] if len(rows) > 1 else [""]
        self.assertEqual(prices, [""])


# ---------------------------------------------------------------- prices/status
class PriceStateTests(unittest.TestCase):
    def setUp(self):
        self.client = workbook(BB, KOKUEN)

    def test_zero_and_suspension_never_become_prices(self):
        self.assertEqual(masai_status(0, False), (None, FetchStatus.UNAVAILABLE))
        self.assertEqual(masai_status("0", False), (None, FetchStatus.UNAVAILABLE))
        self.assertEqual(masai_status(12000, True), (None, FetchStatus.SUSPENDED))
        self.assertEqual(masai_status("12000", False), (None, FetchStatus.ERROR))
        self.assertEqual(_price([{"grade": "未開封", "buyPrice": 0}]),
                         (None, FetchStatus.UNAVAILABLE))
        self.assertEqual(_price([{"grade": "未開封", "buyPrice": "買取停止中"}]),
                         (None, FetchStatus.SUSPENDED))
        self.assertEqual(_price([{"grade": "未開封", "buyPrice": "1,000〜2,000"}]),
                         (None, FetchStatus.ERROR))
        with self.assertRaises(ValueError):
            rec("masai", "ブラックボルト", "シュリンクあり", 0)

    def test_stale_error_suspended_unavailable_excluded_from_summary(self):
        publish_prices(self.client, [
            ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 10000)]),
            ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 50000),
                              rec("masai", "黒炎の支配者", "シュリンクあり", 7000)]),
            ShopRun("lounge", [rec("lounge", "ブラックボルト", "シュリンクなし", 40000)])])
        # masai: ブラックボルト disappears (stale); lounge scope fails (error).
        publish_prices(self.client, [
            ShopRun("masai", [rec("masai", "黒炎の支配者", "シュリンクあり", 7100, at=T2)]),
            ShopRun("lounge", [], {"未開封": "HTTP 500", "シュリンクなし": "HTTP 500"}, T2)])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), (50000, "stale"))
        self.assertEqual(row["masai_first_fetched_at"], T1.isoformat())
        self.assertEqual((row["lounge_second_price"], row["lounge_second_status"]),
                         (40000, "error"))
        self.assertEqual(row["lounge_second_fetched_at"], T1.isoformat())
        self.assertEqual(row["lounge_second_attempted_at"], T2.isoformat())
        self.assertEqual(row["lounge_second_issue"], "HTTP 500")
        self.assertEqual((row["first_highest"], row["first_median"]), (10000, 10000))
        self.assertEqual((row["second_highest"], row["second_median"]), ("", ""))
        # Homura was not run: its cells unchanged.
        self.assertEqual((row["homura_first_price"], row["homura_first_status"]),
                         (10000, "success"))
        self.assertEqual(row["homura_first_attempted_at"], T1.isoformat())
        # Recovery.
        publish_prices(self.client, [
            ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 52000, at=T3),
                              rec("masai", "黒炎の支配者", "シュリンクあり", 7100, at=T3)]),
            ShopRun("lounge", [rec("lounge", "ブラックボルト", "シュリンクなし", 41000, at=T3)])])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_status"], row["masai_first_issue"]), ("success", ""))
        self.assertEqual((row["lounge_second_status"], row["lounge_second_issue"]), ("success", ""))
        self.assertEqual((row["first_highest"], row["first_median"]), (52000, 31000))
        self.assertEqual(row["second_highest"], 41000)

    def test_unavailable_then_failure_is_not_a_price(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", None, status=FetchStatus.UNAVAILABLE)])])
        publish_prices(self.client, [ShopRun("masai", [], {"シュリンクあり": "boom"}, T2)])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), ("", "error"))
        self.assertEqual(row["first_highest"], "")

    def test_new_product_is_review_candidate_and_master_rows_untouched(self):
        before = [r[:] for r in self.client.grids["商品マスタ"]]
        report = publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000),
            rec("masai", "まったく新しい弾", "シュリンクあり", 9000)])])
        master = self.client.grids["商品マスタ"]
        self.assertEqual(master[:len(before)], before)
        self.assertEqual(len(master), len(before) + 1)
        self.assertEqual(master[-1][MASTER_HEADERS.index("登録状態")], "要確認")
        self.assertEqual(report["unmatched"], {"マサイ": ["まったく新しい弾"]})


# ---------------------------------------------------------------- structure
class StructureTests(unittest.TestCase):
    def _published(self, header):
        client = workbook(BB, KOKUEN, header=header)
        publish_prices(client, [
            ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000)]),
            ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 20000),
                              rec("masai", "黒炎の支配者", "シュリンクなし", 6000)]),
            ShopRun("lounge", [rec("lounge", "黒炎の支配者", "シュリンクなし", 6500)])])
        publish_prices(client, [ShopRun("masai", [], {"シュリンクあり": "x"}, T2)])
        return by_heading(client)

    def test_fully_shuffled_headings_publish_identically(self):
        canonical = self._published(None)
        header = COMPARISON_HEADERS[:]
        random.Random(7).shuffle(header)
        self.assertEqual(self._published(header), canonical)

    def test_extra_operator_column_is_preserved(self):
        header = COMPARISON_HEADERS[:]
        header.insert(5, "メモ")
        client = workbook(BB, header=header)
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        client.grids["BOX価格比較"][1][5] = "手書きメモ"
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 21000, at=T2)])])
        self.assertEqual(client.grids["BOX価格比較"][1][5], "手書きメモ")
        self.assertEqual(cells(client, "ブラックボルト")["masai_first_price"], 21000)

    def _assert_blocked(self, client, mutate):
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        mutate(client)
        snapshot = client.snapshot()
        client.writes.clear()
        with self.assertRaises(ValueError):
            publish_prices(client, [ShopRun("masai", [
                rec("masai", "ブラックボルト", "シュリンクあり", 1)])])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.snapshot(), snapshot)

    def test_duplicate_master_id_blocks_before_write(self):
        self._assert_blocked(workbook(BB, KOKUEN),
                             lambda c: c.grids["商品マスタ"].append(list(BB)))

    def test_renamed_comparison_heading_blocks_before_write(self):
        def rename(c):
            c.grids["BOX価格比較"][0][c.grids["BOX価格比較"][0].index("ラウンジ・第2取得状態")] = "状態"
        self._assert_blocked(workbook(BB, KOKUEN), rename)

    def test_duplicate_comparison_heading_blocks_before_write(self):
        def dup(c):
            h = c.grids["BOX価格比較"][0]
            h[h.index("北斎（無・カット）")] = "マサイ（有・未開封）"
        self._assert_blocked(workbook(BB, KOKUEN), dup)

    def test_comparison_name_edit_breaking_identity_blocks(self):
        def edit(c):
            h = c.grids["BOX価格比較"][0]
            c.grids["BOX価格比較"][1][h.index("正規化名")] = "ブラックボルトdx"
        self._assert_blocked(workbook(BB, KOKUEN), edit)

    def test_master_normalized_name_edit_blocks(self):
        def edit(c):
            c.grids["商品マスタ"][1][MASTER_HEADERS.index("正規化名")] = "別名"
        self._assert_blocked(workbook(BB, KOKUEN), edit)

    def test_settings_heading_change_stops_pipeline_before_any_write(self):
        client = workbook(BB)
        client.grids["設定・ログ"][0][SETTINGS_HEADERS.index("件数急減閾値")] = "閾値"
        snapshot = client.snapshot()
        with self.assertRaises(ValueError):
            run_all(client, factory=lambda shop: Fake(error=AssertionError("not called")))
        self.assertEqual(client.snapshot(), snapshot)


# ---------------------------------------------------------------- pipeline
class PipelineAdversarialTests(unittest.TestCase):
    def test_bad_settings_row_only_affects_that_store_and_drop_is_per_condition(self):
        client = workbook(BB)
        layout = read_layout(client)
        grid = client.grids["設定・ログ"]
        grid[layout["stores"]["ラウンジ"][0] - 1][6] = 1.5          # invalid threshold
        grid[layout["stores"]["マサイ"][0] - 1][2:4] = [10, 10]     # previous counts
        masai = CollectionResult([rec("masai", "ブラックボルト", "シュリンクあり", 20000)],
                                 {"シュリンクあり": 7, "シュリンクなし": 6}, T1, {})
        homura = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T1, {})
        fakes = {"masai": Fake(masai), "homura": Fake(homura),
                 "lounge": Fake(error=AssertionError("must not be collected"))}
        out = run_all(client, factory=lambda s: fakes[s.shop_id], now=lambda: T1)
        self.assertEqual(out["stores"]["ラウンジ"]["state"], "error")
        self.assertEqual(out["stores"]["マサイ"]["state"], "warning")
        warnings = out["stores"]["マサイ"]["warnings"]
        self.assertEqual(len(warnings), 1)               # 30% exactly is not a drop
        self.assertIn("シュリンクなし", warnings[0])
        row = cells(client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["homura_first_price"]), (20000, 19000))

    def test_run_log_after_many_store_rows_and_wraparound(self):
        client = workbook(BB)
        log_row = read_layout(client)["log_row"]
        grid = client.grids["設定・ログ"]
        for i in range(LAST_ROW - log_row):
            grid.append([f"t{i}", "ホムラ", "全件取得", "success", i, f"d{i}"])
        settings_before = [r[:] for r in grid[:log_row]]
        append_run_log(client, "全件取得", "success", 1, "newest", shop="マサイ", now=T2)
        self.assertEqual(client.grids["設定・ログ"][:log_row], settings_before)
        logs = [r for r in client.get_values(f"'設定・ログ'!A{log_row + 1}:F{LAST_ROW}")
                if any(r)]
        # Trimmed once to leave TRIM_ROOM free rows (E14), oldest first.
        self.assertEqual(len(logs), LAST_ROW - log_row - TRIM_ROOM)
        self.assertEqual(logs[-1][5], "newest")
        self.assertEqual(logs[0][5], f"d{TRIM_ROOM + 1}")

    def test_malformed_collector_result_does_not_block_other_stores(self):
        """Regression (fixed 2026-12-10) for pipeline.py:57-66: only the collect_with_report() call is inside
        try; post-processing of the result (result.counts at line 66, records
        at 68) is not.  A masai collector returning None raises
        AttributeError out of run_all and ホムラ's valid prices are never
        published.  Expected: マサイ state=error, ホムラ published."""
        client = workbook(BB)
        homura = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T1, {})
        fakes = {"homura": Fake(homura), "masai": Fake(None),
                 "lounge": Fake(error=RuntimeError("down"))}
        try:
            out = run_all(client, factory=lambda s: fakes[s.shop_id], now=lambda: T1)
        except AttributeError:
            out = None
        self.assertIsNotNone(out)
        self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19000)


# ---------------------------------------------------------------- migration
def legacy_workbook(extra_logs=0):
    master = [MASTER_HEADERS[:], BB, KOKUEN]
    rows = [LEGACY_COMPARISON_HEADERS[:]]
    for display in ("ブラックボルト", "黒炎の支配者"):
        row = {h: "" for h in LEGACY_COMPARISON_HEADERS}
        row.update({"商品名": display, "商品種別": "ポケカBOX", "発売日": 45000,
                    "最高値（有・未開封）": 19000, "中央値（有・未開封）": 19000,
                    "ホムラ（有・未開封）": 19000, "更新日時": "2026-12-10 17:36",
                    "商品ID": product_id("pokemon", "box", display), "正規化名": display,
                    "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box",
                    "ホムラ・第1取得状態": "success", "ホムラ・第1取得元URL": "https://h/",
                    "ホムラ・第1掲載状態": "シュリンクあり", "ホムラ・第1取得日時": T1.isoformat(),
                    "ホムラ・第2取得状態": "unlisted"})
        rows.append([row[h] for h in LEGACY_COMPARISON_HEADERS])
    settings = [LEGACY_SETTINGS_HEADERS + ["", "表示順", "商品名順"],
                ["ホムラ", "ON", 58, 41, "2026-12-10 17:36", "success", 0.3, "手動実行のみ"],
                [], [], LOG_HEADERS[:]]
    settings += [[f"2026-12-{i:02d}", "ホムラ", "全件取得", "success", i, f"log{i}"]
                 for i in range(1 + extra_logs)]
    return MemorySheets({"BOX価格比較": rows, "商品マスタ": master, "設定・ログ": settings},
                        column_counts={"BOX価格比較": 28, "商品マスタ": 12, "設定・ログ": 11})


class MigrationAdversarialTests(unittest.TestCase):
    def test_second_run_issues_no_writes_or_structural_requests(self):
        client = legacy_workbook()
        migrate(client)
        writes, requests = len(client.writes), len(client.requests)
        migrate(client)
        self.assertEqual((len(client.writes), len(client.requests)), (writes, requests))

    def test_long_log_and_sort_setting_survive_and_publish_works_after(self):
        client = legacy_workbook(extra_logs=60)
        old_logs = [r[:6] for r in client.grids["設定・ログ"][4:]]
        old_master = [r[:] for r in client.grids["商品マスタ"]]
        migrate(client, enable_stores=("masai", "lounge"))
        layout = read_layout(client)
        new_logs = [r[:6] for r in client.grids["設定・ログ"][layout["log_row"] - 1:]]
        self.assertEqual(new_logs, old_logs)
        first = client.get_values("'設定・ログ'!A1:Z1")[0]
        self.assertEqual(first[first.index("表示順") + 1], "商品名順")
        self.assertEqual(client.grids["商品マスタ"], old_master)
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "黒炎の支配者", "シュリンクあり", 8000)])])
        row = cells(client, "黒炎の支配者")
        self.assertEqual((row["homura_first_price"], row["masai_first_price"]), (19000, 8000))
        self.assertEqual(row["first_median"], 13500)
        # Run log row count +append still below the heading.
        append_run_log(client, "全件取得", "success", 1, "after", shop="マサイ", now=T2)
        self.assertEqual(read_layout(client)["log_row"], layout["log_row"])

    def test_unknown_layouts_refused_without_mutation(self):
        cases = []
        a = legacy_workbook()
        h = a.grids["BOX価格比較"][0]
        h[3] = "ホムラ価格"                            # renamed legacy heading
        cases.append(a)
        b = legacy_workbook()
        b.grids["設定・ログ"][0][2] = "件数"             # settings heading renamed
        cases.append(b)
        c = legacy_workbook()
        c.grids["設定・ログ"].append(LOG_HEADERS[:])      # duplicated log heading
        cases.append(c)
        d = legacy_workbook()
        d.column_counts["BOX価格比較"] = 30               # unexpected extra width
        cases.append(d)
        for client in cases:
            snap = client.snapshot()
            with self.assertRaises(ValueError):
                migrate(client)
            self.assertEqual(client.snapshot(), snap)
            self.assertEqual(client.writes, [])


if __name__ == "__main__":
    unittest.main()
