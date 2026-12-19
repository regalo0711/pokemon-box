"""SNS ワークフローが止まっていても、定期実行（publish_prices）が期限切れ SNS 価格を使わない。

MemorySheets だけで試験する（スプレッドシートには書かない）。helper は test_sns_publish を再利用。
"""
import unittest
from datetime import datetime, timedelta, timezone

from pokemon_box import export as ex
from pokemon_box.export import ShopRun, compare_store_columns, publish_prices
from pokemon_box.sheet_schema import BOX_SPEC, header_index, shop_key
from pokemon_box.shops import SHOP_BY_ID, SHOP_FIELDS, SHOPS
from pokemon_box.sns_ocr import export as sx
from pokemon_box.sns_ocr import publish as sp
from pokemon_box.sns_ocr.models import Condition

from test_sns_export import obs
from test_sns_publish import (NOW, SNS, WEB, cells, main_run, records, seven_lookup, web,
                              workbook)

UTC = timezone.utc


def main_run_at(client, at):
    """定期実行（WEB 店舗だけ ShopRun。SNS ジョブは動かない）を ``at`` の時刻で。"""
    from pokemon_box.sheet_logging import read_layout, store_settings
    layout = read_layout(client)
    disabled = {s.shop_id for s in SHOPS if not store_settings(layout, s.label)["enabled"]}
    runs = [ShopRun("homura", [web("homura", "ブラックボルト", "シュリンクあり", 20000),
                               web("homura", "ホワイトフレア", "シュリンクあり", 15000),
                               web("homura", "ホワイトフレア", "シュリンクなし", 12000)]),
            ShopRun("masai", [web("masai", "ブラックボルト", "シュリンクなし", 16000)])]
    return publish_prices(client, runs, disabled=disabled, seven_day=seven_lookup(at), now=at)


def web_cells(client, name):
    c = cells(client, name)
    return {k: v for k, v in c.items()
            if any(k.startswith(f"{s}_") for s in WEB)}


class ShopTtlTests(unittest.TestCase):
    def test_only_sns_stores_have_ttl(self):
        for shop in SHOPS:
            want = 24 if shop.shop_id in SNS else None
            self.assertEqual(shop.price_ttl_hours, want, shop.shop_id)
            if shop.shop_id in SNS:
                self.assertIsNone(shop.collector)          # 取得モジュールは無いまま

    def test_issue_text_matches_sns_job(self):
        self.assertEqual(ex.EXPIRED_ISSUE, sp.EXPIRED_ISSUE)
        self.assertEqual(timedelta(hours=SHOP_BY_ID["maison"].price_ttl_hours), sx.SNS_TTL)

    def test_price_expired_rules(self):
        now = NOW
        self.assertFalse(ex.price_expired("bancho", (now - timedelta(hours=23)).isoformat(), now))
        self.assertFalse(ex.price_expired("bancho", (now - timedelta(hours=24)).isoformat(), now))
        self.assertTrue(ex.price_expired("bancho", (now - timedelta(hours=25)).isoformat(), now))
        self.assertTrue(ex.price_expired("bancho", "", now))
        self.assertTrue(ex.price_expired("bancho", "壊れた日時", now))
        self.assertTrue(ex.price_expired("bancho", "2026-12-19T10:00:00", now))   # 時差なし→安全側
        # 時差の違う表記でも同じ瞬間で比べる
        self.assertFalse(ex.price_expired("bancho", "2026-12-19T01:00:00+00:00", now))
        # WEB 店舗は期限なし（古くても対象外にしない）
        self.assertFalse(ex.price_expired("homura", "", now))
        self.assertFalse(ex.price_expired("homura", "2020-01-01T00:00:00+09:00", now))


class MainRunExpiryTests(unittest.TestCase):
    def setUp(self):
        self.client = workbook()
        main_run(self.client)
        current, history, _ = records()
        sp.publish_sns(self.client, current, history, now=NOW)

    def test_within_24h_main_run_keeps_sns(self):
        before = cells(self.client, "ブラックボルト")
        report = main_run_at(self.client, NOW + timedelta(hours=6))   # 投稿 10:00 → 翌 00:00
        after = cells(self.client, "ブラックボルト")
        for shop in SNS:
            for p in ("first", "second"):
                for f in SHOP_FIELDS:
                    key = shop_key(shop, p, f)
                    self.assertEqual(before[key], after[key], key)
        self.assertEqual((after["first_highest"], after["second_highest"]), (21000, 17000))
        self.assertEqual(report["expired"], 0)

    def test_30h_later_without_sns_job_clears_and_excludes(self):
        report = main_run_at(self.client, NOW + timedelta(hours=30))
        bb, wf = cells(self.client, "ブラックボルト"), cells(self.client, "ホワイトフレア")
        for key in ("bancho_first", "bancho_second", "maison_first"):
            self.assertEqual(bb[f"{key}_price"], "", key)
            self.assertEqual(bb[f"{key}_status"], "unlisted", key)
            self.assertEqual(bb[f"{key}_issue"], sp.EXPIRED_ISSUE, key)
            self.assertTrue(bb[f"{key}_source_url"], key)               # 出所は残す
        self.assertEqual(bb["bancho_first_fetched_at"], "2026-12-19T10:00:00+09:00")
        self.assertEqual((bb["first_highest"], bb["second_highest"]), (20000, 16000))
        self.assertEqual((wf["daruma_nagano_first_price"], wf["first_highest"]), ("", 15000))
        self.assertEqual(report["expired"], 4)   # 番長2・メゾン1・だるま長野1（BOX価格比較）
        # 2回目は何も変えない（期限切れセルは success ではない）
        self.assertEqual(main_run_at(self.client, NOW + timedelta(hours=31))["expired"], 0)

    def test_main_run_and_sns_job_leave_identical_cells(self):
        other = workbook()
        main_run(other)
        current, history, _ = records()
        sp.publish_sns(other, current, history, now=NOW)
        later = NOW + timedelta(hours=30)
        main_run_at(self.client, later)            # 定期実行だけ
        sp.expire_only(other, later)               # SNS ジョブの期限切れ除外
        main_run_at(other, later)                  # その後の定期実行
        for name in ("ブラックボルト", "ホワイトフレア"):
            a, b = cells(self.client, name), cells(other, name)
            for shop in SNS:
                for p in ("first", "second"):
                    for f in SHOP_FIELDS:
                        key = shop_key(shop, p, f)
                        self.assertEqual(a[key], b[key], key)
            self.assertEqual(a["first_highest"], b["first_highest"])

    def test_web_columns_unchanged_by_expiry(self):
        reference = workbook()
        main_run(reference)
        main_run_at(reference, NOW + timedelta(hours=30))     # SNS 価格なしの定期実行
        main_run_at(self.client, NOW + timedelta(hours=30))   # 期限切れ SNS 価格ありの定期実行
        for name in ("ブラックボルト", "ホワイトフレア"):
            self.assertEqual(web_cells(self.client, name), web_cells(reference, name))

    def test_refetched_old_pop_keeps_original_validity(self):
        # 投稿 10:00 の POP を翌日 09:00 に読み直しても 取得日時 は投稿時刻のまま→延長しない
        reread = NOW + timedelta(hours=15)
        cur, hist, _ = sx.to_price_records(
            [obs("bancho", "ブラックボルト", Condition.SEALED, 21000)], now=reread)
        self.assertEqual(cur[0].fetched_at, datetime(2026, 12, 19, 10, 0, tzinfo=sx.JST))
        sp.publish_sns(self.client, cur, hist, now=reread)
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual(bb["bancho_first_fetched_at"], "2026-12-19T10:00:00+09:00")
        main_run_at(self.client, NOW + timedelta(hours=17))   # 翌 11:00 = 投稿から25時間
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual((bb["bancho_first_price"], bb["first_highest"]), ("", 20000))

    def test_off_store_behaves_as_before(self):
        row = next(r for r in self.client.grids["設定・ログ"] if r and r[0] == "番長")
        row[1] = "OFF"
        main_run_at(self.client, NOW + timedelta(hours=30))
        bb = cells(self.client, "ブラックボルト")
        # OFF は従来どおり stale（停止中）で価格を残し、最高値に含めない
        self.assertEqual((bb["bancho_first_status"], bb["bancho_first_price"]), ("stale", 21000))
        self.assertEqual(bb["bancho_first_issue"], ex.STOPPED_ISSUE)
        self.assertEqual(bb["first_highest"], 20000)
        # ON のメゾンは期限切れで外れる
        self.assertEqual(bb["maison_first_status"], "unlisted")

    def test_expired_sns_shop_run_is_not_compared(self):
        # SNS 価格が ShopRun で渡されても（古い投稿）比較・最高値に残らない
        client = workbook()
        current, _, _ = records()
        runs = [ShopRun("homura", [web("homura", "ブラックボルト", "シュリンクあり", 20000)])]
        runs += sx.shop_runs(current, {s: True for s in SNS})
        publish_prices(client, runs, now=NOW + timedelta(hours=30))
        bb = cells(client, "ブラックボルト")
        self.assertEqual((bb["bancho_first_price"], bb["first_highest"]), ("", 20000))


class CompareColumnsTests(unittest.TestCase):
    def test_now_keyword_is_optional_and_filters_expired(self):
        client = workbook()
        main_run(client)
        current, history, _ = records()
        sp.publish_sns(client, current, history, now=NOW)
        header = client.grids[BOX_SPEC.sheet][0]
        ix = header_index(header, BOX_SPEC.columns)
        row = next(r for r in client.grids[BOX_SPEC.sheet][1:]
                   if r[ix["display_name"]] == "ブラックボルト")
        row = list(row) + [""] * len(header)
        args = (row, header, "pokemon", "box", BOX_SPEC)
        self.assertEqual(compare_store_columns(*args)["first_highest"], 21000)        # 従来どおり
        self.assertEqual(compare_store_columns(*args, now=NOW)["first_highest"], 21000)
        self.assertEqual(compare_store_columns(*args, now=NOW + timedelta(hours=30))
                         ["first_highest"], 20000)
        row[ix[shop_key("bancho", "first", "fetched_at")]] = ""
        self.assertEqual(compare_store_columns(*args, now=NOW)["first_highest"], 20500)


if __name__ == "__main__":
    unittest.main()
