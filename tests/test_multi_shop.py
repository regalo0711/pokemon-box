"""Multi-store layout, migration, matching and failure isolation."""
import unittest
from datetime import datetime, timezone

from collectors.common import CollectionResult, parse_price
from pokemon_box.export import ShopRun, product_id, publish_prices
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.migration import LEGACY_COMPARISON_HEADERS, migrate, plan
from pokemon_box.models import FetchStatus, make_record
from pokemon_box.normalize import match_key
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_logging import append_run_log, read_layout, store_settings
from pokemon_box.sheet_schema import (COMPARISON_COLUMNS, COMPARISON_HEADERS,
                                      LEGACY_SETTINGS_HEADERS, LOG_HEADERS,
                                      MASTER_HEADERS, SETTINGS_HEADERS,
                                      VISIBLE_COMPARISON_COUNT, header_index)
from pokemon_box.shops import SHOPS

# Stores ON in the official sheet (北斎 and the SNS stores stay OFF).
LIVE_SHOPS = ("homura", "masai", "lounge")

T1 = datetime(2026, 12, 10, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 11, tzinfo=timezone.utc)


def rec(shop, name, cond, price, *, raw=None, at=T1, status=FetchStatus.SUCCESS):
    return make_record(shop_id=shop, raw_name=raw or name, product_name=name,
                       game_type="pokemon", product_type="box", raw_condition=cond,
                       price=price, fetched_at=at, source_url=f"https://{shop}.example/",
                       status=status)


def master_row(display, normalized, alias="", official=""):
    return [display, "ポケカBOX", 45000, alias, "確定", "調査済み", product_id("pokemon", "box", normalized),
            normalized, "pokemon", "box", "https://example.com/src", official]


def workbook(*masters):
    settings = [SETTINGS_HEADERS + ["", "表示順", "発売日が新しい順"]]
    for shop in SHOPS:
        settings.append([shop.label, "ON" if shop.shop_id in LIVE_SHOPS else "OFF", "", "", "", "",
                         0.3, "", "", ""])
    settings += [[], [], LOG_HEADERS[:]]
    return MemorySheets({"BOX価格比較": [COMPARISON_HEADERS[:]],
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


class MatchKeyTests(unittest.TestCase):
    def test_store_decorations_reduce_to_master_title(self):
        for title in ("『ハドウシーカー』(M7)", "ポケモンカードゲーム MEGA 拡張パック「ハドウシーカー」",
                      "【BOX】ハドウシーカー [M7]", "ハドウシーカー BOX"):
            self.assertEqual(match_key(title), "ハドウシーカー", title)

    def test_dx_never_collapses_to_regular(self):
        regular = match_key("ブラックボルト")
        for title in ("ブラックボルトDX", "【拡張パックデラックス】 ブラックボルト",
                      "ブラックボルト(デラックス)", "拡張パックデラックス「ブラックボルト」"):
            self.assertNotEqual(match_key(title), regular, title)
            self.assertEqual(match_key(title), "ブラックボルトdx", title)

    def test_distinguishing_words_are_kept(self):
        self.assertNotEqual(match_key("ポケモンカード151"), match_key("ポケモンカード"))
        self.assertNotEqual(match_key("スカーレットex"), match_key("バイオレットex"))
        self.assertNotEqual(match_key("シャイニースターV"), match_key("シャイニートレジャーex"))

    def test_parse_price_never_returns_zero(self):
        for text in ("0", "0円", "", "-", "1,000〜2,000", "価格未定", None, 0, -5):
            self.assertIsNone(parse_price(text), text)
        self.assertEqual(parse_price("¥12,000"), 12000)
        self.assertEqual(parse_price("６，６００円"), 6600)


class CrossStorePublishTests(unittest.TestCase):
    def setUp(self):
        self.client = workbook(master_row("ブラックボルト", "ブラックボルト"),
                               master_row("ブラックボルトDX", "ブラックボルトdx", "ブラックボルトDX"))

    def test_other_store_titles_join_existing_ids_and_aggregate(self):
        publish_prices(self.client, [
            ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000)]),
            ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 20000,
                                  raw="『ブラックボルト』(SV11B)"),
                              rec("masai", "ブラックボルトdx", "シュリンクなし", 30000)]),
        ])
        regular, dx = cells(self.client, "ブラックボルト"), cells(self.client, "ブラックボルトDX")
        self.assertEqual((regular["first_highest"], regular["first_median"]), (20000, 19500))
        self.assertEqual(regular["masai_first_raw_name"], "『ブラックボルト』(SV11B)")
        self.assertEqual(dx["masai_second_price"], 30000)
        self.assertEqual(dx["first_highest"], "")
        self.assertEqual(len(self.client.grids["商品マスタ"]), 3)

    def test_unmatched_title_becomes_review_candidate_without_touching_master(self):
        before = [r[:] for r in self.client.grids["商品マスタ"]]
        report = publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "未登録の新弾", "シュリンクなし", 5000)])])
        master = self.client.grids["商品マスタ"]
        self.assertEqual(master[:3], before)
        self.assertEqual(master[3][4], "要確認")
        self.assertIn("マサイ", master[3][5])
        self.assertEqual(report["unmatched"], {"マサイ": ["未登録の新弾"]})
        entry = next(e for e in report["resolution"] if e["raw_name"] == "未登録の新弾")
        self.assertEqual(entry["match"], "新規（商品マスタへ要確認で追加）")

    def test_lounge_unmatched_titles_are_reported_but_never_added(self):
        before = [r[:] for r in self.client.grids["商品マスタ"]]
        report = publish_prices(self.client, [ShopRun("lounge", [
            rec("lounge", "蒼空の激突", "未開封", 9_000_000),
            rec("lounge", "ブラックボルト", "未開封", 19500)])])
        self.assertEqual(self.client.grids["商品マスタ"], before)
        self.assertFalse(any("蒼空の激突" in map(str, row)
                             for row in self.client.grids["BOX価格比較"]))
        self.assertEqual(report["unmatched"], {"ラウンジ": ["蒼空の激突"]})
        entries = {e["raw_name"]: e for e in report["resolution"]}
        self.assertEqual(entries["蒼空の激突"]["match"], "未照合")
        self.assertFalse(entries["蒼空の激突"]["compared"])
        self.assertTrue(entries["ブラックボルト"]["compared"])
        self.assertEqual(cells(self.client, "ブラックボルト")["lounge_first_price"], 19500)

    def test_fuzzy_title_matching_two_products_is_left_out(self):
        client = workbook(master_row("A版", "a版", "共通"), master_row("B版", "b版", "共通 BOX"))
        publish_prices(client, [ShopRun("homura", [rec("homura", "a版", "シュリンクあり", 8000)])])
        report = publish_prices(client, [ShopRun("masai", [
            rec("masai", "『共通』(X1)", "シュリンクあり", 9000)])])
        self.assertEqual(report["ambiguous"], {"マサイ": ["『共通』(X1)"]})
        self.assertEqual(len(client.grids["商品マスタ"]), 3)
        self.assertEqual(cells(client, "A版")["masai_first_price"], "")

    def test_two_listings_for_one_cell_are_both_excluded(self):
        publish_prices(self.client, [ShopRun("homura", [
            rec("homura", "ブラックボルト", "シュリンクあり", 19000)])])
        report = publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000),
            rec("masai", "『ブラックボルト』", "シュリンクあり", 1000)])])
        self.assertIn("マサイ", report["ambiguous"])
        self.assertEqual(cells(self.client, "ブラックボルト")["masai_first_price"], "")

    def test_unknown_condition_is_kept_out_of_comparison(self):
        # The Lounge-only rule does not apply to any other store: a plain
        # 「未開封」 from マサイ stays out of the comparison.
        report = publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "未開封", 99999),
            rec("masai", "ブラックボルト", "シュリンクなし", 16000)])])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual(row["first_highest"], "")
        self.assertEqual(row["second_highest"], 16000)
        self.assertEqual(report["excluded"], {"マサイ": ["ブラックボルト/未開封"]})

    def test_lounge_plain_unopened_is_compared_in_the_first_group(self):
        publish_prices(self.client, [ShopRun("homura", [
            rec("homura", "ブラックボルト", "シュリンクあり", 19000),
            rec("homura", "ブラックボルト", "シュリンクなし", 17000)])])
        report = publish_prices(self.client, [ShopRun("lounge", [
            rec("lounge", "ブラックボルト", "未開封", 19500),
            rec("lounge", "ブラックボルト", "シュリンクなし", 16300)])])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual(report["excluded"], {})
        self.assertEqual((row["lounge_first_price"], row["lounge_second_price"]), (19500, 16300))
        self.assertEqual(row["lounge_first_raw_condition"], "未開封")  # kept as published
        self.assertEqual((row["first_highest"], row["first_median"]), (19500, 19250))
        self.assertEqual((row["second_highest"], row["second_median"]), (17000, 16650))

    def test_store_not_run_keeps_its_cells_and_failed_scope_keeps_price(self):
        publish_prices(self.client, [
            ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000)]),
            ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        publish_prices(self.client, [ShopRun("masai", [], {"シュリンクあり": "HTTP 503"}, T2)])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["homura_first_price"], row["homura_first_status"]), (19000, "success"))
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), (20000, "error"))
        self.assertEqual(row["masai_first_fetched_at"], T1.isoformat())
        self.assertEqual(row["masai_first_attempted_at"], T2.isoformat())
        self.assertEqual(row["masai_first_issue"], "HTTP 503")
        self.assertEqual((row["first_highest"], row["first_median"]), (19000, 19000))
        # Recovery on the next successful run.
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 21000, at=T2)])])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_status"], row["masai_first_issue"]), ("success", ""))
        self.assertEqual(row["first_highest"], 21000)

    def test_missing_listing_with_price_is_stale_and_never_listed_is_blank(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルトdx", "シュリンクあり", 30000, at=T2)])])
        regular = cells(self.client, "ブラックボルト")
        self.assertEqual((regular["masai_first_price"], regular["masai_first_status"]),
                         (20000, "stale"))
        self.assertEqual(regular["first_highest"], "")
        self.assertEqual(regular["masai_second_status"], "unlisted")
        self.assertEqual(regular["masai_second_issue"], "")

    def test_suspended_and_unavailable_are_blank_and_distinct(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", None, status=FetchStatus.SUSPENDED),
            rec("masai", "ブラックボルト", "シュリンクなし", None, status=FetchStatus.UNAVAILABLE)])])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), ("", "suspended"))
        self.assertEqual((row["masai_second_price"], row["masai_second_status"]), ("", "unavailable"))

    def test_reordered_store_columns_still_publish(self):
        rows = self.client.grids["BOX価格比較"]
        a, b = rows[0].index("マサイ（有・未開封）"), rows[0].index("北斎（無・カット）")
        rows[0][a], rows[0][b] = rows[0][b], rows[0][a]
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        row_values = self.client.grids["BOX価格比較"][1]
        self.assertEqual(row_values[b], 20000)
        self.assertEqual(row_values[a], "")

    def test_same_new_product_from_two_stores_becomes_one_candidate(self):
        report = publish_prices(self.client, [
            ShopRun("masai", [rec("masai", "テラスタルフェスex", "シュリンクあり", 14500)]),
            ShopRun("lounge", [rec("lounge", "テラスタルフェス ex", "シュリンクなし", 13400)])])
        self.assertEqual(report["new_products"], 1)
        self.assertEqual(len(self.client.grids["商品マスタ"]), 4)
        row = cells(self.client, "テラスタルフェスex")
        self.assertEqual((row["masai_first_price"], row["lounge_second_price"]), (14500, 13400))

    def test_broken_collector_result_is_contained_to_that_store(self):
        report = publish_prices(self.client, [
            ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000)]),
            ShopRun("masai", [rec("homura", "ブラックボルト", "シュリンクあり", 1)])])
        self.assertIn("マサイ", report["store_errors"])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual(row["homura_first_price"], 19000)
        self.assertEqual(row["masai_first_price"], "")

    def test_identity_corruption_stops_before_any_write(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        self.client.grids["商品マスタ"][1][6] = "homura-0000000000000000"
        self.client.writes.clear()
        with self.assertRaises(ValueError):
            publish_prices(self.client, [ShopRun("masai", [
                rec("masai", "ブラックボルト", "シュリンクあり", 1)])])
        self.assertEqual(self.client.writes, [])


class FakeCollector:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    def collect_with_report(self):
        if self.error:
            raise self.error
        return self.result


class PipelineTests(unittest.TestCase):
    def test_one_store_crash_does_not_stop_others_and_marks_error(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        publish_prices(client, [ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 20000)])])
        homura = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000, at=T2)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T2, {})
        lounge = CollectionResult([rec("lounge", "ブラックボルト", "シュリンクなし", 16000, at=T2)],
                                  {"未開封": 0, "シュリンクなし": 1}, T2, {})
        fakes = {"homura": FakeCollector(homura), "lounge": FakeCollector(lounge),
                 "masai": FakeCollector(error=RuntimeError("site down"))}
        out = run_all(client, factory=lambda shop: fakes[shop.shop_id], now=lambda: T2)
        self.assertEqual(out["stores"]["マサイ"]["state"], "error")
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")
        self.assertEqual(out["stores"]["北斎"]["state"], "skipped")
        row = cells(client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), (20000, "error"))
        self.assertEqual(row["homura_first_price"], 19000)
        self.assertEqual(row["lounge_second_price"], 16000)
        layout = read_layout(client)
        masai = store_settings(layout, "マサイ")
        masai_row = layout["stores"]["マサイ"][1]
        self.assertEqual(masai_row[masai["columns"]["取得状態"]], "エラー（error）")
        self.assertIn("site down", masai_row[masai["columns"]["エラー詳細"]])
        logs = client.get_values("'設定・ログ'!A1:F1000")
        self.assertTrue(any(r[1:3] == ["マサイ", "取得失敗"] for r in logs if len(r) > 2))
        self.assertEqual(masai_row[masai["columns"]["最終更新日時"]], "")

    def test_count_drop_over_threshold_warns_but_publishes(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        layout = read_layout(client)
        n = layout["stores"]["マサイ"][0]
        client.grids["設定・ログ"][n - 1][2:4] = [10, 10]
        result = CollectionResult([rec("masai", "ブラックボルト", "シュリンクあり", 20000)],
                                  {"シュリンクあり": 6, "シュリンクなし": 10}, T1, {})
        out = run_all(client, only=("masai",),
                      factory=lambda shop: FakeCollector(result))
        self.assertEqual(out["stores"]["マサイ"]["state"], "warning")
        self.assertIn("40.0%", out["stores"]["マサイ"]["warnings"][0])
        self.assertEqual(cells(client, "ブラックボルト")["masai_first_price"], 20000)

    def test_off_store_and_hold_store_are_not_collected(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        n = read_layout(client)["stores"]["マサイ"][0]
        client.grids["設定・ログ"][n - 1][1] = "OFF"
        called = []
        out = run_all(client, only=("masai", "hokusai"),
                      factory=lambda shop: called.append(shop) or FakeCollector())
        self.assertEqual(called, [])
        self.assertEqual(out["publish"], None)
        self.assertEqual(out["stores"]["北斎"]["state"], "skipped")


def legacy_workbook():
    master = [MASTER_HEADERS[:], master_row("ブラックボルト", "ブラックボルト")]
    comparison = [LEGACY_COMPARISON_HEADERS[:]]
    row = {h: "" for h in LEGACY_COMPARISON_HEADERS}
    row.update({"商品名": "ブラックボルト", "商品種別": "ポケカBOX", "発売日": 45000,
                "最高値（有・未開封）": 19000, "中央値（有・未開封）": 19000,
                "ホムラ（有・未開封）": 19000, "更新日時": "2026-12-10 17:36",
                "商品ID": product_id("pokemon", "box", "ブラックボルト"),
                "正規化名": "ブラックボルト", "ゲーム種別（内部）": "pokemon",
                "商品区分（内部）": "box", "ホムラ・第1取得状態": "success",
                "ホムラ・第1取得元URL": "https://api.example/", "ホムラ・第1掲載状態": "シュリンクあり",
                "ホムラ・第1取得日時": T1.isoformat()})
    comparison.append([row[h] for h in LEGACY_COMPARISON_HEADERS])
    settings = [LEGACY_SETTINGS_HEADERS + ["", "表示順", "発売日が新しい順"],
                ["ホムラ", "ON", 58, 41, "2026-12-10 17:36", "success", 0.3, "手動実行のみ"],
                [], [], LOG_HEADERS[:],
                ["2026-12-10 16:31", "ホムラ", "全件取得", "success", 99, "66商品を更新"]]
    return MemorySheets({"BOX価格比較": comparison, "商品マスタ": master, "設定・ログ": settings},
                        column_counts={"BOX価格比較": 28, "商品マスタ": 12, "設定・ログ": 11})


class MigrationTests(unittest.TestCase):
    def test_migration_preserves_values_log_and_sort_setting(self):
        client = legacy_workbook()
        before_master = [r[:] for r in client.grids["商品マスタ"]]
        steps = migrate(client, enable_stores=("masai",))
        self.assertEqual(steps["new_store_rows"], [s.label for s in SHOPS[1:]])
        rows = client.grids["BOX価格比較"]
        self.assertEqual(rows[0], COMPARISON_HEADERS)
        self.assertEqual(rows[0][VISIBLE_COMPARISON_COUNT - 1], "更新日時")
        row = cells(client, "ブラックボルト")
        self.assertEqual((row["homura_first_price"], row["homura_first_source_url"]),
                         (19000, "https://api.example/"))
        self.assertEqual(row["masai_first_price"], "")
        self.assertEqual(client.grids["商品マスタ"], before_master)
        layout = read_layout(client)
        self.assertEqual(store_settings(layout, "ホムラ")["counts"],
                         {"シュリンクあり件数": 58, "シュリンクなし件数": 41})
        self.assertTrue(store_settings(layout, "マサイ")["enabled"])
        self.assertFalse(store_settings(layout, "北斎")["enabled"])
        logs = client.get_values(f"'設定・ログ'!A{layout['log_row']}:F1000")
        self.assertEqual(logs[1][5], "66商品を更新")
        first = client.get_values("'設定・ログ'!A1:Z1")[0]
        self.assertEqual(first[first.index("表示順") + 1], "発売日が新しい順")
        homura_row = layout["stores"]["ホムラ"][1]
        self.assertEqual(homura_row[layout["columns"]["備考"]], "手動実行のみ")

    def test_migration_is_idempotent_and_refuses_unknown_layout(self):
        client = legacy_workbook()
        migrate(client)
        snapshot = client.snapshot()
        steps = migrate(client)
        self.assertIsNone(steps["comparison"])
        self.assertEqual(steps["new_store_rows"], [])
        self.assertEqual(client.snapshot(), snapshot)
        broken = legacy_workbook()
        broken.grids["BOX価格比較"][0][3] = "別の見出し"
        with self.assertRaisesRegex(ValueError, "neither"):
            plan(broken)

    def test_store_rows_shortage_is_refused_before_any_change(self):
        client = legacy_workbook()
        for n in range(2, 5):
            while len(client.grids["設定・ログ"]) < n:
                client.grids["設定・ログ"].append([])
        rows = client.grids["設定・ログ"]
        log_at = next(i for i, r in enumerate(rows) if r[:6] == LOG_HEADERS)
        rows[log_at:log_at] = [[f"他店{i}", "OFF", 0, 0, "", "", 0.3, ""] for i in range(20)]
        snapshot = client.snapshot()
        with self.assertRaisesRegex(ValueError, "not enough free store rows"):
            migrate(client)
        self.assertEqual(client.snapshot(), snapshot)
        self.assertEqual(client.requests, [])

    def test_more_store_rows_never_overwrite_the_run_log(self):
        client = legacy_workbook()
        migrate(client)
        layout = read_layout(client)
        self.assertGreater(layout["log_row"], 1 + len(SHOPS) + 1)
        append_run_log(client, "全件取得", "success", 1, "test", shop="マサイ", now=T2)
        logs = client.get_values(f"'設定・ログ'!A{layout['log_row']}:F1000")
        self.assertEqual([r[5] for r in logs[1:]], ["66商品を更新", "test"])
        self.assertEqual(len(read_layout(client)["stores"]), len(SHOPS))


if __name__ == "__main__":
    unittest.main()
