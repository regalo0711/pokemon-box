"""5-sheet layout: ポケカセット価格比較 and ワンピBOX価格比較 share the publish,
partial-update, count and history code with BOX価格比較 without touching it."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collectors.common import (CARTON, ONE_PIECE_BOX, SPECIAL_SET, TARGET_BOX,
                               CollectionError, CollectionResult, RawListing)
from collectors.extra import merge_raw
from collectors.hokusai import classify_other
from collectors.lounge import classify as lounge_classify
from pokemon_box import history
from pokemon_box.category_sheets import add_category_sheets
from pokemon_box.export import ShopRun, product_id, publish_prices
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.models import FetchStatus, make_record
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_schema import (BOX_SPEC, COMPARISON_COLUMNS, COMPARISON_HEADERS,
                                      LOG_HEADERS, MASTER_HEADERS, ONE_PIECE_SPEC,
                                      SET_SPEC, SETTINGS_HEADERS, VISIBLE_COMPARISON_COUNT,
                                      header_index)
from pokemon_box.shops import SHOPS

AT = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)
LATER = AT + timedelta(hours=3)
URL = "https://example.com/list"
ON = ("homura", "hokusai", "masai", "lounge")


def master_row(name, game, kind, date, label="ポケカBOX"):
    row = dict.fromkeys(MASTER_HEADERS, "")
    row.update({"商品名": name, "商品種別": label, "発売日": date, "登録状態": "確定",
                "商品ID": product_id(game, kind, name.lower()), "正規化名": name.lower(),
                "ゲーム種別（内部）": game, "商品区分（内部）": kind})
    return [row[h] for h in MASTER_HEADERS]


def workbook(categories=True, master=()):
    settings = [SETTINGS_HEADERS + ["", "表示順", "発売日が新しい順"]]
    for shop in SHOPS:
        settings.append([shop.label, "ON" if shop.shop_id in ON else "OFF", "", "", "", "",
                         0.3, "", "", ""])
    settings += [[], [], LOG_HEADERS[:]]
    box_row = [""] * len(COMPARISON_HEADERS)
    idx = header_index(COMPARISON_HEADERS, COMPARISON_COLUMNS)
    name = "メガブレイブ"
    for key, value in {"display_name": name, "product_label": "ポケカBOX",
                       "product_id": product_id("pokemon", "box", name),
                       "normalized_name": name, "game_type": "pokemon",
                       "product_type": "box", "homura_first_price": 7000,
                       "homura_first_status": "success",
                       "homura_first_source_url": URL}.items():
        box_row[idx[key]] = value
    client = MemorySheets({
        "BOX価格比較": [COMPARISON_HEADERS[:], box_row],
        "商品マスタ": [MASTER_HEADERS[:], master_row(name, "pokemon", "box", 45870), *master],
        "設定・ログ": settings})
    if categories:
        add_category_sheets(client)
    return client


def set_rec(shop, name, price, when=AT, status=FetchStatus.SUCCESS):
    return make_record(shop_id=shop, raw_name=name, game_type="pokemon",
                       product_type="special_set", raw_condition="未開封", price=price,
                       fetched_at=when, source_url=URL, status=status)


def op_rec(shop, code, label, price, when=AT):
    return make_record(shop_id=shop, raw_name=f"x【{code}】", product_name=code,
                       game_type="one_piece", product_type="box", raw_condition=label,
                       price=price, fetched_at=when, source_url=URL)


def rows_of(client, spec):
    grid = client.grids[spec.sheet]
    idx = header_index(grid[0], spec.columns)
    return {r[idx["normalized_name"]]: r for r in grid[1:] if any(v not in ("", None) for v in r)}, idx


class LayoutTests(unittest.TestCase):
    def test_box_sheet_layout_v2(self):
        # Spec v2 §1: A 商品名, B・C 当店, D..Q stores, R・S 最高値 (hidden), T.. internal.
        self.assertEqual(len(COMPARISON_HEADERS), 124)
        self.assertEqual(VISIBLE_COMPARISON_COUNT, 17)
        self.assertEqual(BOX_SPEC.headers, COMPARISON_HEADERS)
        self.assertEqual(COMPARISON_HEADERS[:4], ["商品名", "当店買取・シュリンクあり",
                                                  "当店買取・シュリンクなし", "ホムラ（有・未開封）"])
        self.assertEqual(COMPARISON_HEADERS[17:20], ["最高値（有・未開封）", "最高値（無・カット）",
                                                     "商品種別"])
        self.assertNotIn("中央値（有・未開封）", COMPARISON_HEADERS)
        # The frozen v1 layout is still defined (migration and transition).
        self.assertEqual(BOX_SPEC.headers_v1[:3], ["商品名", "最高値（有・未開封）", "最高値（無・カット）"])
        self.assertEqual(BOX_SPEC.headers_v1[17:19], ["中央値（有・未開封）", "中央値（無・カット）"])
        self.assertEqual(len(BOX_SPEC.headers_v1), 124)

    def test_added_sheets_layout(self):
        self.assertEqual((len(SET_SPEC.headers), SET_SPEC.visible_count), (66, 9))
        self.assertEqual(SET_SPEC.headers[:3], ["商品名", "当店買取・未開封", "ホムラ（未開封）"])
        self.assertEqual(SET_SPEC.headers[9], "最高値（未開封）")
        self.assertNotIn("最高値（無・カット）", SET_SPEC.headers)  # no empty second price
        self.assertEqual((len(ONE_PIECE_SPEC.headers), ONE_PIECE_SPEC.visible_count), (124, 17))
        self.assertEqual(ONE_PIECE_SPEC.headers[1:3], ["当店買取・テープ未カット", "当店買取・テープカット"])
        self.assertIn("マサイ（テープカット）", ONE_PIECE_SPEC.headers)
        for spec in (SET_SPEC, ONE_PIECE_SPEC):
            visible = spec.headers[:spec.visible_count]
            self.assertIn("商品名", visible)
            for heading in ("発売日", "更新日時", "商品種別", f"最高値（{spec.groups[0][2]}）"):
                self.assertNotIn(heading, visible)  # hidden (spec v2 §1)
            self.assertTrue(spec.headers[spec.visible_count].startswith("最高値"))

    def test_adding_sheets_leaves_the_three_sheets_and_is_idempotent(self):
        client = workbook(categories=False)
        before = {name: [r[:] for r in client.grids[name]] for name in client.grids}
        result = add_category_sheets(client)
        self.assertEqual(result["created"], [SET_SPEC.sheet, ONE_PIECE_SPEC.sheet])
        for name, grid in before.items():
            self.assertEqual(client.grids[name], grid)
        self.assertEqual(client.grids[SET_SPEC.sheet][0], SET_SPEC.headers)
        self.assertEqual(min(client.meta[SET_SPEC.sheet]["hidden_columns"]), 9)
        self.assertEqual(client.meta[ONE_PIECE_SPEC.sheet]["frozen"][0], 1)
        self.assertEqual(add_category_sheets(client)["created"], [])

    def test_a_sheet_with_other_headings_is_refused(self):
        client = workbook(categories=False)
        client.batch_update([{"addSheet": {"properties": {"title": SET_SPEC.sheet}}}])
        client.batch_update_values([{"range": f"'{SET_SPEC.sheet}'!A1:B1",
                                     "values": [["商品名", "メモ"]]}])
        with self.assertRaises(ValueError):
            add_category_sheets(client)


class PublishTests(unittest.TestCase):
    def test_sets_publish_to_their_sheet_only(self):
        client = workbook()
        box = [r[:] for r in client.grids["BOX価格比較"]]
        publish_prices(client, [ShopRun("homura", [set_rec("homura", "スペシャルBOX ヒロシマ", 9000)]),
                                ShopRun("lounge", [set_rec("lounge", "スペシャルBOX ヒロシマ", 9500)])],
                       SET_SPEC)
        self.assertEqual(client.grids["BOX価格比較"], box)
        rows, idx = rows_of(client, SET_SPEC)
        row = rows["スペシャルbox ヒロシマ"]
        self.assertEqual((row[idx["homura_first_price"]], row[idx["lounge_first_price"]]),
                         (9000, 9500))
        self.assertEqual(row[idx["first_highest"]], 9500)
        self.assertEqual(row[idx["product_label"]], "ポケカスペシャルセット")
        master = client.grids["商品マスタ"]
        self.assertEqual(master[-1][MASTER_HEADERS.index("登録状態")], "要確認")
        self.assertEqual(master[1][MASTER_HEADERS.index("商品ID")],
                         product_id("pokemon", "box", "メガブレイブ"))  # existing ID kept

    def test_a_set_never_joins_a_box_and_box_records_stay_out_of_set_sheet(self):
        client = workbook()
        report = publish_prices(client, [ShopRun("homura", [set_rec("homura", "メガブレイブ", 3000)])],
                                SET_SPEC)
        rows, _ = rows_of(client, SET_SPEC)
        pid = product_id("pokemon", "special_set", "メガブレイブ")
        self.assertNotEqual(pid, product_id("pokemon", "box", "メガブレイブ"))
        self.assertEqual(report["new_products"], 1)
        # A BOX record handed to the set sheet is contained to that store.
        box = make_record(shop_id="masai", raw_name="メガブレイブ", game_type="pokemon",
                          product_type="box", raw_condition="シュリンクあり", price=7000,
                          fetched_at=AT, source_url=URL)
        report = publish_prices(client, [ShopRun("homura", [set_rec("homura", "メガブレイブ", 3100, LATER)]),
                                         ShopRun("masai", [box])], SET_SPEC)
        self.assertIn("マサイ", report["store_errors"])
        rows, idx = rows_of(client, SET_SPEC)
        self.assertEqual(rows["メガブレイブ"][idx["homura_first_price"]], 3100)

    def test_one_piece_two_prices_by_series_code(self):
        client = workbook()
        publish_prices(client, [ShopRun("homura", [op_rec("homura", "op-18", "テープ付", 5800)]),
                                ShopRun("masai", [op_rec("masai", "op-18", "テープ付き", 5700),
                                                  op_rec("masai", "op-18", "テープカット", 4900)])],
                       ONE_PIECE_SPEC)
        rows, idx = rows_of(client, ONE_PIECE_SPEC)
        row = rows["op-18"]
        self.assertEqual((row[idx["first_highest"]], row[idx["second_highest"]]), (5800, 4900))
        self.assertEqual(row[idx["homura_second_price"]], "")  # no tape-cut price: blank

    def test_failed_category_keeps_previous_prices_and_excludes_them(self):
        client = workbook()
        publish_prices(client, [ShopRun("homura", [op_rec("homura", "op-18", "テープ付", 5800)]),
                                ShopRun("masai", [op_rec("masai", "op-18", "テープ付き", 5700)])],
                       ONE_PIECE_SPEC)
        publish_prices(client, [ShopRun("homura", [], {"ワンピースBOX": "HTTP 503"}, LATER),
                                ShopRun("masai", [op_rec("masai", "op-18", "テープ付き", 5600, LATER)])],
                       ONE_PIECE_SPEC)
        rows, idx = rows_of(client, ONE_PIECE_SPEC)
        row = rows["op-18"]
        self.assertEqual(row[idx["homura_first_price"]], 5800)        # kept
        self.assertEqual(row[idx["homura_first_status"]], "error")
        self.assertEqual(row[idx["masai_first_price"]], 5600)         # updated
        self.assertEqual(row[idx["first_highest"]], 5600)             # old price left out

    def test_release_date_order_in_a_category_sheet(self):
        client = workbook(master=(
            master_row("OP-01", "one_piece", "box", 44799, "ワンピースBOX"),
            master_row("OP-18", "one_piece", "box", 46000, "ワンピースBOX")))
        publish_prices(client, [ShopRun("homura", [op_rec("homura", "op-01", "テープ付", 30000),
                                                   op_rec("homura", "op-18", "テープ付", 5800)])],
                       ONE_PIECE_SPEC)
        grid = client.grids[ONE_PIECE_SPEC.sheet]
        idx = header_index(grid[0], ONE_PIECE_SPEC.columns)
        self.assertEqual([r[idx["normalized_name"]] for r in grid[1:3]], ["op-18", "op-01"])
        self.assertEqual(grid[1][idx["release_date"]], 46000)


class Collector:
    def __init__(self, result):
        self.result = result

    def collect_with_report(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def box_result(shop):
    record = make_record(shop_id=shop, raw_name="メガブレイブ", game_type="pokemon",
                         product_type="box",
                         raw_condition="未開封" if shop == "lounge" else "シュリンクあり",
                         price=7100, fetched_at=AT, source_url=URL)
    label = "未開封" if shop == "lounge" else "シュリンクあり"
    raw = [RawListing(shop, "メガブレイブ", 7100, label, URL, AT, TARGET_BOX,
                      price_group="first", status="success")]
    return CollectionResult([record], {label: 1}, AT, {}, raw)


def categories_for(results):
    return lambda shop_id, box: Collector(results[shop_id]) if shop_id in results else None


class PipelineTests(unittest.TestCase):
    def run_all(self, client, results, categories=("pokemon_sets", "one_piece_box"), raw_dir=None):
        return run_all(client, factory=lambda shop: Collector(box_result(shop.shop_id)),
                       categories=categories, category_factory=categories_for(results),
                       raw_dir=raw_dir, run_info={"run_id": "t-1"})

    def test_box_publish_is_identical_with_or_without_categories(self):
        plain, extended = workbook(), workbook()
        self.run_all(plain, {}, categories=())
        self.run_all(extended, {"homura": CollectionResult(
            [set_rec("homura", "スペシャルBOX ヒロシマ", 9000)], {}, AT, {}, [])})
        self.assertEqual(plain.grids["BOX価格比較"], extended.grids["BOX価格比較"])
        self.assertEqual(len(rows_of(extended, SET_SPEC)[0]), 1)

    def test_one_failing_category_store_leaves_the_others(self):
        client = workbook()
        result = self.run_all(client, {
            "homura": CollectionResult([set_rec("homura", "スペシャルBOX ヒロシマ", 9000),
                                        op_rec("homura", "op-18", "テープ付", 5800)], {}, AT, {}, []),
            "masai": CollectionError("HTTP 503")})
        self.assertEqual(result["stores"]["ホムラ"]["state"], "success")
        self.assertEqual(result["stores"]["マサイ"]["state"], "warning")
        self.assertIn("ワンピースBOX", result["stores"]["マサイ"]["category_failures"])
        self.assertEqual(result["publish"]["matched"]["マサイ"], 1)  # BOX still published
        self.assertEqual(result["categories"]["one_piece_box"]["products"], 1)

    def test_set_counts_are_logged_apart_from_box_counts(self):
        client = workbook()
        sets = [set_rec("lounge", f"スペシャルBOX {n}", 9000) for n in range(10)]
        self.run_all(client, {"lounge": CollectionResult(sets, {}, AT, {}, [])})
        log = client.grids["設定・ログ"]
        details = [(r[1], r[4], r[5]) for r in log if len(r) > 5 and r[2] == "状態別件数"]
        self.assertIn(("ラウンジ", 10, "ポケカセット/未開封"), details)
        self.assertIn(("ラウンジ", 1, "未開封"), details)  # the BOX count stays its own
        # Next run: the set count drops to 2 → a warning, prices still published.
        result = self.run_all(client, {"lounge": CollectionResult(sets[:2], {}, LATER, {}, [])})
        warnings = result["stores"]["ラウンジ"]["warnings"]
        self.assertTrue(any("special_set/ポケカセット/未開封" in w for w in warnings))
        self.assertFalse(any(w.endswith("/未開封: 前回1件、今回1件") for w in warnings))
        self.assertEqual(result["categories"]["pokemon_sets"]["records"], 2)

    def test_a_missing_category_sheet_is_skipped_not_an_error(self):
        client = workbook(categories=False)
        result = self.run_all(client, {"homura": CollectionResult(
            [set_rec("homura", "スペシャルBOX ヒロシマ", 9000)], {}, AT, {}, [])})
        self.assertIn("skipped", result["categories"]["pokemon_sets"])
        self.assertEqual(result["publish"]["matched"]["ホムラ"], 1)
        self.assertNotIn(SET_SPEC.sheet, client.grids)

    def test_history_keeps_every_category_listing_once(self):
        client = workbook()
        listing = RawListing("homura", "スペシャルBOX ヒロシマ", 9000, "未開封", URL, AT,
                             "スペシャルBOX", price_group="first", status="success")
        excluded = RawListing("homura", "【バラセット】30th", 13200, "未開封品のみ", URL, AT,
                              SPECIAL_SET, note="状態「バラセット」")
        with tempfile.TemporaryDirectory() as tmp:
            self.run_all(client, {"homura": CollectionResult(
                [set_rec("homura", "スペシャルBOX ヒロシマ", 9000)], {}, AT, {},
                [listing, excluded])}, raw_dir=Path(tmp))
            observations, _ = history.load_csv(Path(tmp) / "history")
        homura = [o for o in observations if o["store_id"] == "homura"]
        self.assertEqual(len(homura), 3)  # BOX + set + kept-apart set
        compared = {o["raw_name"]: o["comparable"] for o in homura}
        self.assertEqual(compared["スペシャルBOX ヒロシマ"], 1)
        self.assertEqual(compared["【バラセット】30th"], 0)
        self.assertEqual(next(o["group"] for o in homura if o["raw_name"] == "スペシャルBOX ヒロシマ"),
                         "未開封")


class FixedBugTests(unittest.TestCase):
    def test_a_name_of_generic_words_never_joins_another_new_product(self):
        # match_key("サン&ムーン") is empty: two such titles must not merge.
        client = workbook()
        report = publish_prices(client, [
            ShopRun("homura", [set_rec("homura", "サン&ムーン", 3000)]),
            ShopRun("lounge", [set_rec("lounge", "強化拡張パック サン&ムーン", 3100)])], SET_SPEC)
        self.assertEqual(report["unmatched"]["ラウンジ"], ["強化拡張パック サン&ムーン"])
        rows, idx = rows_of(client, SET_SPEC)
        self.assertEqual(rows["サン&ムーン"][idx["lounge_first_price"]], "")

    def test_attache_case_is_a_set_not_a_carton(self):
        for classify in (classify_other, lounge_classify):
            self.assertEqual(classify("ロケット団の栄光 アタッシュケースセット"), SPECIAL_SET)
        self.assertEqual(classify_other("アタッシュケース"), SPECIAL_SET)
        self.assertEqual(classify_other("メガブレイブ 1カートン"), CARTON)
        self.assertEqual(classify_other("ケース(20BOX入り)"), CARTON)
        self.assertEqual(lounge_classify("メガブレイブ カートン"), CARTON)
        self.assertEqual(lounge_classify("メガブレイブ"), TARGET_BOX)

    def test_a_row_read_by_both_collectors_is_kept_once(self):
        box = [RawListing("lounge", "A セット", "9000", "未開封", URL, AT, SPECIAL_SET),
               RawListing("lounge", "B", "7000", "未開封", URL, AT, TARGET_BOX)]
        extra = [RawListing("lounge", "A セット", "9000", "未開封", URL, AT, "スペシャルBOX",
                            price_group="first", status="success")]
        merged = merge_raw(box, extra)
        self.assertEqual([(x.raw_name, x.category) for x in merged],
                         [("B", TARGET_BOX), ("A セット", "スペシャルBOX")])

    def test_history_labels_follow_the_category(self):
        self.assertEqual(history.GROUP_LABELS_BY_CATEGORY[ONE_PIECE_BOX],
                         {"first": "テープ未カット", "second": "テープカット"})
        self.assertEqual(history.GROUP_LABELS_BY_CATEGORY[TARGET_BOX]["first"], "シュリンクあり")


if __name__ == "__main__":
    unittest.main()
