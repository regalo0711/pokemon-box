"""Raw data saved before matching, Lounge first-group rule end to end,
column widths kept, and no clear-then-write anywhere in an update."""
import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from collectors.common import (PACK, SPECIAL_SET, TARGET_BOX, CollectionResult, RawListing,
                               raw_from_record)
from pokemon_box.backup import create_backup
from pokemon_box.export import ShopRun, publish_prices, sort_comparison
from pokemon_box.migration import migrate
from pokemon_box.models import FetchStatus
from pokemon_box.pipeline import run_all
from pokemon_box.restore import restore
from pokemon_box.sheet_schema import (COMPARISON_HEADERS, COMPARISON_SHEET, MASTER_SHEET,
                                      MIN_COLUMN_WIDTHS, column_letter)

from test_backup_restore import decorated_legacy
from test_multi_shop import FakeCollector, T2, cells, master_row, rec, workbook

F_TO_Q = [COMPARISON_HEADERS.index(h) for h in MIN_COLUMN_WIDTHS]


def lounge_result(*, failures=None):
    plain = rec("lounge", "ブラックボルト", "未開封", 19500, at=T2)
    bare = rec("lounge", "ブラックボルト", "シュリンクなし", 16300, raw="ブラックボルト ※シュリンクなし",
               at=T2)
    vintage = rec("lounge", "蒼空の激突", "未開封", None, at=T2, status=FetchStatus.OVER_LIMIT)
    broken = rec("lounge", "壊れた価格", "未開封", None, at=T2, status=FetchStatus.ERROR)
    raw = [raw_from_record(plain, "19500"), raw_from_record(bare, "16300"),
           raw_from_record(vintage, "13000000"), raw_from_record(broken, "abc"),
           RawListing("lounge", "ブラックボルト（未開封パック）", "9000", "未開封",
                      "https://lounge.example/p", T2, PACK, note="パック（BOX単位ではない）"),
           RawListing("lounge", "スペシャルBOX ポケモンセンターヒロシマ", "9500", "未開封",
                      "https://lounge.example/s", T2, SPECIAL_SET, note="スペシャルセット")]
    return CollectionResult([plain, bare, vintage, broken], {"未開封": 3, "シュリンクなし": 1}, T2,
                            failures or {}, raw)


def homura_result():
    first = rec("homura", "ブラックボルト", "シュリンクあり", 19400, at=T2)
    second = rec("homura", "ブラックボルト", "シュリンクなし", 17000, at=T2)
    return CollectionResult([first, second], {"シュリンクあり": 1, "シュリンクなし": 1}, T2, {},
                            [raw_from_record(first, 19400), raw_from_record(second, 17000)])


def read_csv(path: Path) -> list[dict]:
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has no UTF-8 BOM"
    return list(csv.DictReader(raw.decode("utf-8-sig").splitlines()))


class RawDataTests(unittest.TestCase):
    def run_stores(self, client, results, tmp):
        fakes = {k: FakeCollector(v) for k, v in results.items()}
        return run_all(client, only=tuple(results), factory=lambda s: fakes[s.shop_id],
                       now=lambda: T2, raw_dir=Path(tmp), run_info={"mode": "test"})

    def test_every_file_is_saved_and_raw_values_are_unchanged(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            self.run_stores(client, {"homura": homura_result(), "lounge": lounge_result()}, tmp)
            out = Path(tmp)
            for name in ("raw/homura.csv", "raw/lounge.csv", "raw/collected.json",
                         "excluded.csv", "errors.csv", "matched/matched.csv",
                         "matched/unmatched.csv", "summary.json"):
                self.assertTrue((out / name).exists(), name)
            lounge = read_csv(out / "raw/lounge.csv")
            self.assertEqual(len(lounge), 6)
            by_name = {r["元の商品名"]: r for r in lounge}
            self.assertEqual(by_name["蒼空の激突"]["掲載原価格"], "13000000")  # unchanged
            self.assertEqual(by_name["蒼空の激突"]["取得状態"], "安全上限による除外")
            self.assertEqual(by_name["壊れた価格"]["取得状態"], "取得失敗（価格の形式不正）")
            self.assertEqual(by_name["ブラックボルト"]["元の商品状態"], "未開封")
            self.assertEqual(by_name["ブラックボルト"]["価格区分"], "第1（有・未開封）")
            self.assertEqual(by_name["ブラックボルト ※シュリンクなし"]["価格区分"], "第2（無・カット）")
            self.assertEqual(by_name["ブラックボルト（未開封パック）"]["商品種別"], "パック")
            self.assertEqual(list(lounge[0])[:5],
                             ["店舗ID", "店舗名", "元の商品名", "正規化後の商品名", "掲載原価格"])
            excluded = {r["元の商品名"] for r in read_csv(out / "excluded.csv")}
            self.assertEqual(excluded, {"ブラックボルト（未開封パック）", "蒼空の激突",
                                        "スペシャルBOX ポケモンセンターヒロシマ"})
            # A price above the safety cap is excluded, not a fetch failure.
            errors = read_csv(out / "errors.csv")
            self.assertEqual([e["元の商品名"] for e in errors], ["壊れた価格"])
            self.assertIn("形式", errors[0]["内容"])
            document = json.loads((out / "raw/collected.json").read_text(encoding="utf-8"))
            self.assertEqual(document["stage"], "取得時点の原データ（照合前）")
            self.assertEqual(document["stores"]["lounge"]["categories"],
                             {TARGET_BOX: 4, PACK: 1, SPECIAL_SET: 1})
            self.assertEqual((document["stores"]["lounge"]["over_limit"],
                              document["stores"]["lounge"]["item_errors"]), (1, 1))
            matched = read_csv(out / "matched/matched.csv")
            unmatched = {r["元の商品名"]: r for r in read_csv(out / "matched/unmatched.csv")}
            self.assertEqual(unmatched["蒼空の激突"]["照合結果"], "未照合")
            # Compared prices in matched.csv equal the published cells.
            row = cells(client, "ブラックボルト")
            published = {(r["店舗ID"], r["価格区分"]): int(r["採用価格"])
                         for r in matched if r["比較対象"] == "比較対象"}
            self.assertEqual(published, {
                ("homura", "第1（有・未開封）"): row["homura_first_price"],
                ("homura", "第2（無・カット）"): row["homura_second_price"],
                ("lounge", "第1（有・未開封）"): row["lounge_first_price"],
                ("lounge", "第2（無・カット）"): row["lounge_second_price"]})
            # Each listing is counted in exactly one bucket; the buckets add up to the total.
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["breakdown"]["stores"]["ラウンジ"], {
                "総取得件数": 6, "対象外商品": 2, "取得失敗": 1, "安全上限除外": 1,
                "照合成功": 2, "未照合": 0, "内訳合計": 6, "整合": True})
            self.assertEqual(summary["breakdown"]["stores"]["ホムラ"]["照合成功"], 2)
            self.assertTrue(summary["breakdown"]["stores"]["ホムラ"]["整合"])
            self.assertIn("安全上限除外", summary["breakdown"]["definitions"])
            import gzip
            text = "".join(gzip.decompress(p.read_bytes()).decode("utf-8-sig")
                           if p.suffix == ".gz" else p.read_text(encoding="utf-8-sig")
                           for p in out.rglob("*") if p.is_file())
            self.assertTrue((out / "history" / "observations.csv.gz").exists())
            for secret in ("ACCESS_TOKEN", "ya29.", "private_key", "Bearer"):
                self.assertNotIn(secret, text)

    def test_raw_data_is_saved_even_when_publishing_stops(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.grids[MASTER_SHEET].append(list(client.grids[MASTER_SHEET][1]))  # duplicate ID
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                self.run_stores(client, {"lounge": lounge_result()}, tmp)
            self.assertEqual(len(read_csv(Path(tmp) / "raw/lounge.csv")), 6)
            summary = json.loads((Path(tmp) / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("duplicate master product_id", summary["matching"]["error"])

    def test_store_crash_is_listed_in_errors(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        fakes = {"homura": FakeCollector(homura_result()),
                 "lounge": FakeCollector(error=RuntimeError("site down"))}
        with tempfile.TemporaryDirectory() as tmp:
            run_all(client, only=("homura", "lounge"), factory=lambda s: fakes[s.shop_id],
                    now=lambda: T2, raw_dir=Path(tmp))
            errors = read_csv(Path(tmp) / "errors.csv")
            self.assertEqual(errors[0]["種別"], "店舗の取得失敗")
            self.assertIn("site down", errors[0]["内容"])


class OverLimitTests(unittest.TestCase):
    def test_price_cap_is_logged_apart_from_failures_and_keeps_success(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"), master_row("蒼空の激突", "蒼空の激突"))
        plain = rec("lounge", "ブラックボルト", "未開封", 19500, at=T2)
        vintage = rec("lounge", "蒼空の激突", "未開封", None, at=T2, status=FetchStatus.OVER_LIMIT)
        result = CollectionResult([plain, vintage], {"未開封": 2, "シュリンクなし": 0}, T2, {},
                                  [raw_from_record(plain, "19500"),
                                   raw_from_record(vintage, "13000000")])
        out = run_all(client, only=("lounge",), factory=lambda s: FakeCollector(result),
                      now=lambda: T2)
        self.assertEqual(out["stores"]["ラウンジ"]["state"], "success")
        self.assertEqual((out["stores"]["ラウンジ"]["item_errors"],
                          out["stores"]["ラウンジ"]["over_limit"]), (0, 1))
        row = cells(client, "蒼空の激突")
        self.assertEqual((row["lounge_first_price"], row["lounge_first_status"]), ("", "over_limit"))
        self.assertIn("安全上限", row["lounge_first_issue"])
        logs = client.get_values("'設定・ログ'!A1:F1000")
        kinds = [r[2] for r in logs if len(r) > 2 and r[1] == "ラウンジ"]
        self.assertIn("安全上限除外", kinds)
        self.assertNotIn("商品取得異常", kinds)


    def test_previous_valid_price_leaves_highest_and_median_after_cap(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        def lounge(price, status=FetchStatus.SUCCESS):
            r = rec("lounge", "ブラックボルト", "未開封", price, at=T2, status=status)
            return CollectionResult([r], {"未開封": 1, "シュリンクなし": 0}, T2, {},
                                    [raw_from_record(r, str(price or 12000000))])
        homura = rec("homura", "ブラックボルト", "シュリンクあり", 20000, at=T2)
        homura_run = CollectionResult([homura], {"シュリンクあり": 1, "シュリンクなし": 0}, T2, {})
        for result in (lounge(30000), lounge(None, FetchStatus.OVER_LIMIT)):
            run_all(client, only=("homura", "lounge"),
                    factory=lambda s, r=result: FakeCollector(homura_run if s.shop_id == "homura" else r),
                    now=lambda: T2)
            row = cells(client, "ブラックボルト")
            if result.records[0].status == FetchStatus.SUCCESS:
                self.assertEqual((row["first_highest"], row["first_median"]), (30000, 25000))
        # The earlier 30,000 yen is no longer used once the price is over the cap.
        self.assertEqual((row["lounge_first_price"], row["lounge_first_status"]), ("", "over_limit"))
        self.assertEqual((row["first_highest"], row["first_median"]), (20000, 20000))


class LoungeRuleTests(unittest.TestCase):
    def test_failed_lounge_scope_keeps_previous_first_price_in_red(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        publish_prices(client, [ShopRun("lounge", lounge_result().records)])
        self.assertEqual(cells(client, "ブラックボルト")["lounge_first_price"], 19500)
        failed = CollectionResult([], {"未開封": 0, "シュリンクなし": 0}, T2,
                                  {"未開封": "HTTP 503", "シュリンクなし": "HTTP 503"})
        publish_prices(client, [ShopRun("lounge", failed.records, failed.failures, T2)])
        row = cells(client, "ブラックボルト")
        self.assertEqual((row["lounge_first_price"], row["lounge_first_status"]), (19500, "error"))
        self.assertEqual(row["lounge_first_issue"], "HTTP 503")
        self.assertEqual(row["lounge_first_fetched_at"], T2.isoformat())  # last success kept
        self.assertEqual(row["first_highest"], "")  # failed cells are not aggregated

    def test_unopened_and_shrinkless_never_share_a_cell(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        publish_prices(client, [ShopRun("lounge", lounge_result().records)])
        row = cells(client, "ブラックボルト")
        self.assertEqual(row["lounge_first_raw_condition"], "未開封")
        self.assertEqual(row["lounge_second_raw_condition"], "シュリンクなし")
        self.assertEqual(row["lounge_second_raw_name"], "ブラックボルト ※シュリンクなし")


class WidthAndWriteMethodTests(unittest.TestCase):
    def test_migration_sets_150px_and_later_updates_keep_widths(self):
        client = decorated_legacy()
        document = create_backup(client)
        migrate(client)
        self.assertEqual([client.column_width(COMPARISON_SHEET, c) for c in F_TO_Q], [150] * 12)
        self.assertEqual(F_TO_Q, list(range(5, 17)))  # F..Q
        client.meta[COMPARISON_SHEET]["widths"][6] = 260  # the operator widens G
        before = dict(client.meta[COMPARISON_SHEET]["widths"])
        client.requests.clear()
        fakes = {"homura": FakeCollector(homura_result()), "lounge": FakeCollector(lounge_result())}
        n = next(i for i, r in enumerate(client.grids["設定・ログ"]) if r and r[0] == "ラウンジ")
        client.grids["設定・ログ"][n][1] = "ON"
        run_all(client, only=("homura", "lounge"), factory=lambda s: fakes[s.shop_id],
                now=lambda: T2)
        sort_comparison(client)
        self.assertEqual(client.meta[COMPARISON_SHEET]["widths"], before)
        kinds = {next(iter(r)) for r in client.requests}
        # number formats, plus the 最終更新 display on A1 only; no width, no clear
        self.assertEqual(kinds, {"numberFormat", "repeatCell"})
        stamp = [r["repeatCell"] for r in client.requests if "repeatCell" in r]
        self.assertEqual([(s["range"]["startRowIndex"], s["range"]["endRowIndex"],
                           s["range"]["startColumnIndex"], s["range"]["endColumnIndex"])
                          for s in stamp], [(0, 1, 0, 1)])
        self.assertNotIn("pixelSize", str(stamp))
        release = COMPARISON_HEADERS.index("発売日")
        self.assertTrue(all(r["dates"] == [release] for r in client.requests
                            if "numberFormat" in r))
        restore(client, document, discard_changes=True)
        migrate(client)
        self.assertEqual([client.column_width(COMPARISON_SHEET, c) for c in F_TO_Q], [150] * 12)

    def test_publish_writes_only_changed_cells_without_clearing(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"),
                          master_row("ホワイトフレア", "ホワイトフレア"))
        publish_prices(client, [ShopRun("homura", homura_result().records + [
            rec("homura", "ホワイトフレア", "シュリンクあり", 18000, at=T2)])])
        client.writes.clear()
        client.requests.clear()
        later = datetime(2026, 12, 12, tzinfo=timezone.utc)
        publish_prices(client, [ShopRun("homura", [
            rec("homura", "ブラックボルト", "シュリンクあり", 19600, at=later),
            rec("homura", "ブラックボルト", "シュリンクなし", 17000, at=later),
            rec("homura", "ホワイトフレア", "シュリンクあり", 18000, at=later)])])
        self.assertFalse(any("clear" in str(r).lower() or "delete" in str(r).lower()
                             for r in client.requests))
        width = column_letter(len(COMPARISON_HEADERS) - 1)
        self.assertFalse(any(w.endswith(f"!A2:{width}2") for w in client.writes))
        self.assertEqual(cells(client, "ホワイトフレア")["homura_first_price"], 18000)


if __name__ == "__main__":
    unittest.main()
