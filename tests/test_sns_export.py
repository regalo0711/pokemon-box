"""承認済み SNS 観測 → 既存の共通形式・比較・価格履歴へのローカル連携試験（標準ライブラリのみ）。

スプレッドシートには書かない。比較の書き込み先はメモリ上の MemorySheets（既存の試験と同じ）。
"""
import csv
import inspect
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pokemon_box import history, seven_day
from pokemon_box.export import ShopRun, product_id, publish_prices
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.models import Condition, FetchStatus, PriceGroup, make_record, output_group
from pokemon_box.normalize import normalize_condition
from pokemon_box.raw_export import RAW_COLUMNS
from pokemon_box.sheet_logging import read_layout, store_settings
from pokemon_box.sheet_schema import (COMPARISON_COLUMNS, COMPARISON_HEADERS, LOG_HEADERS,
                                      MASTER_HEADERS, SETTINGS_HEADERS, BOX_SPEC, header_index)
from pokemon_box.shops import SHOPS
from pokemon_box.sns_ocr import export as sx
from pokemon_box.sns_ocr.models import Availability, PriceKind, Review, SnsObservation
from pokemon_box.store_order import REQUESTED_ORDER, apply_store_order

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 19, 18, 0, tzinfo=JST)
RECENT = "2026-12-19T10:00:00+09:00"
SNS = ("daruma_nagano", "bancho", "maison")


def pid(name, game="pokemon", kind="box"):
    return product_id(game, kind, name)


def obs(shop, name, cond, price, *, game="pokemon", kind="box", pkind=PriceKind.NORMAL,
        review=Review.AUTO, posted=RECENT, pop_date="", raw_condition="", note="",
        availability=Availability.AVAILABLE, product_id=None, slot="r1c1", url=""):
    return SnsObservation(
        shop_id=shop, image_id="0123456789abcdef", image_name="x.jpg", slot=slot,
        product_id=pid(name, game, kind) if product_id is None else product_id,
        product_name=name, raw_name=f"{name}（POP）", game_type=game, product_type=kind,
        condition=cond, raw_condition=raw_condition, price=price, price_kind=pkind,
        availability=availability, conditions_note=note, pop_date=pop_date, posted_at=posted,
        source_url=url, review=review)


def master_row(display, normalized):
    return [display, "ポケカBOX", 45000, "", "確定", "調査済み", pid(normalized),
            normalized, "pokemon", "box", "https://example.com/src", ""]


def workbook(on):
    settings = [SETTINGS_HEADERS + ["", "表示順", "発売日が新しい順"]]
    for shop in SHOPS:
        settings.append([shop.label, "ON" if shop.shop_id in on else "OFF", "", "", "", "",
                         0.3, "", "", ""])
    settings += [[], [], LOG_HEADERS[:]]
    return MemorySheets({"BOX価格比較": [COMPARISON_HEADERS[:]],
                         "商品マスタ": [MASTER_HEADERS[:], master_row("ブラックボルト", "ブラックボルト"),
                                        master_row("ホワイトフレア", "ホワイトフレア")],
                         "設定・ログ": settings})


def cells(client, display):
    rows = client.grids["BOX価格比較"]
    ix = header_index(rows[0], COMPARISON_COLUMNS)
    for row in rows[1:]:
        if row[ix["display_name"]] == display:
            row = row + [""] * len(rows[0])
            return {key: row[i] for key, i in ix.items()}
    raise KeyError(display)


def web(shop, name, cond, price):
    return make_record(shop_id=shop, raw_name=name, product_name=name, game_type="pokemon",
                       product_type="box", raw_condition=cond, price=price,
                       fetched_at=NOW - timedelta(hours=1), source_url=f"https://{shop}.example/")


def sample():
    """3店舗の承認済み観測（比較できるもの・できないもの両方）。"""
    return [
        # 番長: 黄帯=シュリンクあり、赤帯=シュリンクなし
        obs("bancho", "ブラックボルト", Condition.SEALED, 21000, raw_condition="黄帯"),
        obs("bancho", "ブラックボルト", Condition.UNSEALED, 17000, raw_condition="赤帯"),
        # だるま長野: 投稿本文の状態、POP日付のみ
        obs("daruma_nagano", "ホワイトフレア", Condition.SEALED, 15500, posted="",
            pop_date="2026-12-19"),
        # メゾン: 通常・店頭限定（店頭限定は比較しない）
        obs("maison", "ブラックボルト", Condition.SEALED, 20500),
        obs("maison", "ホワイトフレア", Condition.SEALED, 99999, pkind=PriceKind.STORE_ONLY,
            note="店頭限定"),
        # 期限切れ（25時間前）: 履歴のみ
        obs("maison", "ホワイトフレア", Condition.UNSEALED, 88888,
            posted=(NOW - timedelta(hours=25)).isoformat()),
        # 未承認・状態不明: 出力しない
        obs("bancho", "ホワイトフレア", Condition.SEALED, 77777, review=Review.PENDING),
        obs("daruma_nagano", "ブラックボルト", Condition.UNKNOWN, 66666),
    ]


class MappingTests(unittest.TestCase):
    CASES = [  # (game, kind, condition, price_kind, raw_condition, group)
        ("pokemon", "box", Condition.SEALED, PriceKind.NORMAL, "シュリンクあり", PriceGroup.FIRST),
        ("pokemon", "box", Condition.UNSEALED, PriceKind.NORMAL, "シュリンクなし", PriceGroup.SECOND),
        ("pokemon", "box", Condition.SEALED, PriceKind.PICKUP, "シュリンクあり", PriceGroup.FIRST),
        ("one_piece", "box", Condition.UNOPENED, PriceKind.NORMAL, "テープ付き", PriceGroup.FIRST),
        ("one_piece", "box", Condition.TAPE_CUT, PriceKind.NORMAL, "テープカット", PriceGroup.SECOND),
        ("pokemon", "special_set", Condition.UNOPENED, PriceKind.NORMAL, "未開封", PriceGroup.FIRST),
        ("pokemon", "box", Condition.SEALED, PriceKind.STORE_ONLY, "店頭限定（シュリンクあり）", None),
        ("one_piece", "carton", Condition.UNOPENED, PriceKind.CARTON, "カートン（未開封）", None),
    ]

    def test_labels_go_through_existing_normalize_and_output_group(self):
        for game, kind, cond, pkind, label, group in self.CASES:
            with self.subTest(label=label):
                o = obs("bancho", "x商品", cond, 10000, game=game, kind=kind, pkind=pkind,
                        raw_condition="黄帯（凡例 上=BOX テープ付き）",
                        product_id=pid("x商品", game, "box" if kind == "carton" else kind))
                _, hist, skipped = sx.to_price_records([o], now=NOW)
                self.assertEqual(len(hist), 1, skipped)
                r = hist[0]
                self.assertEqual(r.raw_condition, label)
                self.assertEqual(r.price_group, group)
                self.assertEqual(output_group(r.game_type, r.product_type,
                                              normalize_condition(label), label, r.shop_id), group)
                if group is None:
                    self.assertEqual(normalize_condition(label), Condition.UNKNOWN)

    def test_pokemon_plain_unopened_and_onepiece_without_tape_evidence_are_not_output(self):
        a = obs("maison", "x商品", Condition.UNOPENED, 10000)
        b = obs("daruma_nagano", "y商品", Condition.UNOPENED, 10000, game="one_piece",
                raw_condition="未開封")
        cur, hist, skipped = sx.to_price_records([a, b], now=NOW)
        self.assertEqual((cur, hist), ([], []))
        self.assertEqual([r for _, r in skipped], [sx.NO_GROUP, sx.NO_TAPE_EVIDENCE])

    def test_not_approved_unknown_unclear_never_output(self):
        items = [obs("bancho", "x商品", Condition.SEALED, 1000, review=Review.PENDING),
                 obs("bancho", "x商品", Condition.SEALED, 1000, review=Review.REJECTED),
                 obs("bancho", "x商品", Condition.UNKNOWN, 1000),
                 obs("bancho", "x商品", Condition.SEALED, None, availability=Availability.STOPPED),
                 obs("bancho", "x商品", Condition.SEALED, 1000,
                     availability=Availability.UNDETERMINED),
                 obs("bancho", "x商品", Condition.SEALED, 1000, product_id=""),
                 obs("bancho", "x商品", Condition.SEALED, 1000, product_id=pid("別商品")),
                 obs("bancho", "x商品", Condition.SEALED, 1000, posted="", pop_date="")]
        cur, hist, skipped = sx.to_price_records(items, now=NOW)
        self.assertEqual((cur, hist), ([], []))
        self.assertEqual([r for _, r in skipped],
                         [sx.NOT_APPROVED, sx.NOT_APPROVED, sx.UNKNOWN_CONDITION, sx.NO_PRICE,
                          sx.NO_PRICE, sx.NO_PRODUCT, sx.ID_MISMATCH, sx.NO_TIME])

    def test_master_names_give_the_canonical_name(self):
        o = obs("bancho", "ポケモンカード151", Condition.SEALED, 30000, product_id=pid("151"))
        self.assertEqual(sx.to_price_records([o], now=NOW)[2][0][1], sx.ID_MISMATCH)
        cur, _, _ = sx.to_price_records([o], now=NOW, master_names={pid("151"): "151"})
        self.assertEqual(cur[0].product_name, "151")
        self.assertEqual(sx.master_names_from_rows(workbook(()).grids["商品マスタ"]),
                         {pid("ブラックボルト"): "ブラックボルト",
                          pid("ホワイトフレア"): "ホワイトフレア"})

    def test_master_lookup_resolves_the_name_the_id_was_made_from(self):
        # 架空の商品：商品IDは別名「ゆめのはこex」から作られ、表示名「YUMEのハコex」とは違う（MEGAドリームex と同じ形）
        alias_pid = pid("ゆめのはこex")
        code_pid = pid("zz-01", "one_piece")
        rows = [["商品ID", "商品名", "商品種別", "発売日", "別名・表記揺れ", "ゲーム", "区分", "公式正式名称"],
                [alias_pid, "YUMEのハコex", "ポケカBOX", "", "ユメノハコ\nゆめのはこex", "pokemon", "box", ""],
                [pid("ブラックボルト"), "ブラックボルト", "ポケカBOX", "", "", "pokemon", "box", ""],
                [code_pid, "架空の海【ZZ-01】", "ワンピースBOX", "", "カクウノウミ", "one_piece", "box", ""],
                ["homura-0000000000000000", "どれにも一致しない", "ポケカBOX", "", "", "pokemon", "box", ""]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "master_lookup.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                csv.writer(f).writerows(rows)
            unresolved, sources = [], {}
            names = sx.master_names_from_lookup(path, unresolved, sources)
        self.assertEqual(names, {alias_pid: "ゆめのはこex", pid("ブラックボルト"): "ブラックボルト",
                                 code_pid: "zz-01"})
        self.assertEqual(sources, {alias_pid: "別名", pid("ブラックボルト"): "商品名", code_pid: "型番"})
        self.assertEqual(unresolved, [("homura-0000000000000000", "どれにも一致しない")])
        # 観測の商品名は表示名（照合で商品マスタの商品名が入る）。表示名から商品IDを作り直すと一致しない
        o = obs("maison", "YUMEのハコex", Condition.SEALED, 12000, product_id=alias_pid)
        self.assertEqual(sx.to_price_records([o], now=NOW)[2][0][1], sx.ID_MISMATCH)
        cur, hist, skipped = sx.to_price_records([o], now=NOW, master_names=names)
        self.assertEqual((len(cur), skipped), (1, []))
        self.assertEqual(cur[0].product_name, "ゆめのはこex")          # 既存の比較と同じ正規化名で結合
        self.assertEqual(product_id("pokemon", "box", cur[0].product_name), alias_pid)
        self.assertEqual(cur[0].raw_name, "YUMEのハコex（POP）")
        entry = sx.resolution_entries(hist, cur)[0]
        self.assertEqual((entry["product_id"], entry["compared"]), (alias_pid, True))
        op = obs("bancho", "架空の海【ZZ-01】", Condition.TAPE_CUT, 9000, game="one_piece", product_id=code_pid)
        self.assertEqual(sx.to_price_records([op], now=NOW, master_names=names)[0][0].product_name, "zz-01")
        # 一致する名前の無い商品は出力しない
        bad = obs("maison", "どれにも一致しない", Condition.SEALED, 5000, product_id="homura-0000000000000000")
        self.assertEqual(sx.to_price_records([bad], now=NOW, master_names=names)[2][0][1], sx.ID_MISMATCH)

    def test_excluded_items_are_never_output(self):
        o = obs("maison", "ブラックボルト", Condition.SEALED, 9000)
        o.match_method = "excluded"
        cur, hist, skipped = sx.to_price_records([o], now=NOW)
        self.assertEqual((cur, hist, [r for _, r in skipped]), ([], [], [sx.EXCLUDED_ITEM]))

    def test_time_and_source(self):
        a = obs("daruma_nagano", "x商品", Condition.SEALED, 1000, posted="", pop_date="2026-12-19")
        b = obs("bancho", "x商品", Condition.UNSEALED, 1000, posted="2026-12-19T09:30:00",
                url="https://x.com/i/status/1")
        cur, _, _ = sx.to_price_records([a, b], now=NOW)
        by_shop = {r.shop_id: r for r in cur}
        self.assertEqual(by_shop["daruma_nagano"].fetched_at, datetime(2026, 12, 19, 0, tzinfo=JST))   # POP 日付だけ → 00:00 から
        self.assertEqual(by_shop["daruma_nagano"].source_url, "sns-pop:0123456789abcdef#r1c1")
        self.assertEqual(by_shop["bancho"].fetched_at, datetime(2026, 12, 19, 9, 30, tzinfo=JST))
        self.assertEqual(by_shop["bancho"].source_url, "https://x.com/i/status/1")
        future = obs("bancho", "x商品", Condition.SEALED, 1000,
                     posted=(NOW + timedelta(hours=3)).isoformat())
        self.assertEqual(sx.to_price_records([future], now=NOW)[2][0][1], sx.FUTURE)


class SelectionTests(unittest.TestCase):
    def test_newest_wins_never_highest(self):
        old = obs("maison", "x商品", Condition.SEALED, 30000, posted="2026-12-19T08:00:00+09:00")
        new = obs("maison", "x商品", Condition.SEALED, 25000, posted="2026-12-19T12:00:00+09:00")
        cur, hist, skipped = sx.to_price_records([new, old], now=NOW)
        self.assertEqual([r.price for r in cur], [25000])
        self.assertEqual(len(hist), 2)
        self.assertEqual(skipped, [(old, sx.SUPERSEDED)])

    def test_normal_and_pickup_same_time_different_price_is_held(self):
        a = obs("maison", "x商品", Condition.SEALED, 25000)
        b = obs("maison", "x商品", Condition.SEALED, 26000, pkind=PriceKind.PICKUP)
        cur, hist, skipped = sx.to_price_records([a, b], now=NOW)
        self.assertEqual(cur, [])
        self.assertEqual(len(hist), 2)
        self.assertEqual({r for _, r in skipped}, {sx.CONFLICT})

    def test_expiry_is_24h(self):
        edge = obs("bancho", "x商品", Condition.SEALED, 1000,
                   posted=(NOW - sx.SNS_TTL).isoformat())
        late = obs("bancho", "y商品", Condition.SEALED, 1000, product_id=pid("y商品"),
                   posted=(NOW - sx.SNS_TTL - timedelta(minutes=1)).isoformat())
        cur, hist, skipped = sx.to_price_records([edge, late], now=NOW)
        self.assertEqual([r.product_name for r in cur], ["x商品"])
        self.assertEqual(len(hist), 2)
        self.assertEqual(skipped, [(late, sx.EXPIRED)])
        self.assertEqual(sx.SNS_TTL, timedelta(hours=24))

    def test_store_only_and_carton_never_current(self):
        items = [obs("maison", "x商品", Condition.SEALED, 50000, pkind=PriceKind.STORE_ONLY),
                 obs("bancho", "op商品", Condition.UNOPENED, 90000, game="one_piece",
                     kind="carton", pkind=PriceKind.CARTON, product_id="carton-id")]
        cur, hist, skipped = sx.to_price_records(items, now=NOW)
        self.assertEqual(cur, [])
        self.assertTrue(all(r.price_group is None for r in hist))
        self.assertEqual([r for _, r in skipped], [sx.STORE_ONLY, sx.CARTON_KIND])
        self.assertEqual([sx.category_of(r) for r in hist], ["対象BOX", "カートン"])


class IntegrationTests(unittest.TestCase):
    """既存の比較（publish_prices・最高値・ON/OFF・表示順）と価格履歴・7日前価格に流す。"""

    def setUp(self):
        self.current, self.history, self.skipped = sx.to_price_records(sample(), now=NOW)

    def publish(self, on):
        client = workbook(on)
        layout = read_layout(client)
        enabled = {s.shop_id: store_settings(layout, s.label)["enabled"] for s in SHOPS}
        disabled = {k for k, v in enabled.items() if not v}
        runs = [ShopRun("homura", [web("homura", "ブラックボルト", "シュリンクあり", 20000),
                                   web("homura", "ホワイトフレア", "シュリンクあり", 15000),
                                   web("homura", "ホワイトフレア", "シュリンクなし", 12000)])]
        runs += sx.shop_runs(self.current, enabled)
        report = publish_prices(client, runs, disabled=disabled, now=NOW)
        return client, report

    def test_current_contents(self):
        got = {(r.shop_id, r.product_name, r.raw_condition, r.price) for r in self.current}
        self.assertEqual(got, {("bancho", "ブラックボルト", "シュリンクあり", 21000),
                               ("bancho", "ブラックボルト", "シュリンクなし", 17000),
                               ("daruma_nagano", "ホワイトフレア", "シュリンクあり", 15500),
                               ("maison", "ブラックボルト", "シュリンクあり", 20500)})
        prices = {r.price for r in self.current}
        for banned in (99999, 88888, 77777, 66666):
            self.assertNotIn(banned, prices)
        self.assertEqual({r.price for r in self.history} - prices, {99999, 88888})

    def test_sns_shops_take_part_like_any_shop_when_on(self):
        client, report = self.publish(("homura",) + SNS)
        bb, wf = cells(client, "ブラックボルト"), cells(client, "ホワイトフレア")
        self.assertEqual(bb["bancho_first_price"], 21000)
        self.assertEqual(bb["bancho_second_price"], 17000)
        self.assertEqual(bb["maison_first_price"], 20500)
        self.assertEqual(bb["first_highest"], 21000)   # 状態別最高値に参加
        self.assertEqual(bb["second_highest"], 17000)
        self.assertEqual(bb["bancho_first_status"], "success")
        self.assertEqual(bb["bancho_first_raw_condition"], "シュリンクあり")
        self.assertEqual(wf["daruma_nagano_first_price"], 15500)
        self.assertEqual(wf["first_highest"], 15500)
        # 店頭限定 99999・期限切れ 88888 は比較に出ない
        self.assertEqual(wf["maison_first_price"], "")
        self.assertEqual(wf["maison_second_price"], "")
        self.assertEqual(wf["second_highest"], 12000)
        grid = client.grids["BOX価格比較"]
        flat = [v for row in grid[1:] for v in row]
        for banned in (99999, 88888, 77777, 66666):
            self.assertNotIn(banned, flat)
        # 商品マスタの既存行に結合（新規行を作らない）
        self.assertEqual(len(client.grids["商品マスタ"]), 3)
        self.assertFalse(report["unmatched"])
        sns_entries = [e for e in report["resolution"] if e["shop_id"] in SNS]
        self.assertEqual(len(sns_entries), 4)
        self.assertTrue(all(e["compared"] and e["product_id"] for e in sns_entries))

    def test_off_shops_are_not_compared(self):
        client, _ = self.publish(("homura", "maison"))
        bb = cells(client, "ブラックボルト")
        self.assertEqual(bb["bancho_first_price"], "")
        self.assertEqual(bb["maison_first_price"], 20500)
        self.assertEqual(bb["first_highest"], 20500)
        self.assertEqual(cells(client, "ホワイトフレア")["first_highest"], 15000)

    def test_no_median_anywhere(self):
        client, _ = self.publish(("homura",) + SNS)
        header = client.grids["BOX価格比較"][0]
        self.assertFalse([h for h in header if "中央値" in str(h)])
        self.assertFalse([k for k in COMPARISON_COLUMNS if "median" in k])
        self.assertNotIn("median", inspect.getsource(sx))

    def test_store_order_keeps_sns_values(self):
        client, _ = self.publish(("homura",) + SNS)
        self.assertTrue(set(SNS) <= set(REQUESTED_ORDER))
        result = apply_store_order(client, BOX_SPEC, REQUESTED_ORDER)
        self.assertTrue(result["changed"])
        bb = cells(client, "ブラックボルト")
        self.assertEqual((bb["bancho_first_price"], bb["maison_first_price"],
                          bb["first_highest"]), (21000, 20500, 21000))

    def test_history_rows_and_seven_day(self):
        run = {"run_id": "local-sns-test", "run_attempt": 1, "mode": "publish", "trigger": "test"}
        observations, runs = sx.history_rows(self.history, self.current, run=run)
        keys = [k for k, _ in history.OBS_COLUMNS]
        self.assertTrue(all(list(o) == keys or set(o) == set(keys) for o in observations))
        self.assertEqual(len(observations), len(self.history))
        comparable = {(o["store_id"], o["price"]) for o in observations if o["comparable"] == 1}
        self.assertEqual(comparable, {(r.shop_id, r.price) for r in self.current})
        by_price = {o["raw_price"]: o for o in observations}
        self.assertEqual(by_price[99999]["comparable"], 0)   # 店頭限定
        self.assertEqual(by_price[99999]["match"], "対象外")
        self.assertEqual(by_price[88888]["comparable"], 0)   # 期限切れ
        self.assertEqual(by_price[21000]["group"], "シュリンクあり")
        self.assertEqual(by_price[21000]["product_id"], pid("ブラックボルト"))
        self.assertEqual({r["store_id"] for r in runs}, set(SNS))
        # 7日前価格: 本番反映の実行として記録された SNS 観測だけが候補になる
        run = {**run, "run_id": "123"}
        observations, runs = sx.history_rows(self.history, self.current, run=run)
        published = {(r["run_id"], str(r["run_attempt"]), r["store_id"]) for r in runs}
        best = {}
        start, end = NOW - timedelta(days=1), NOW + timedelta(hours=1)
        for n, o in enumerate(observations, 2):
            row = {seven_day._OBS[k]: v for k, v in o.items()}
            seven_day._consider(row, n, start, end, published, best)
        got = {k: v[2] for k, v in best.items()}
        self.assertEqual(got[(pid("ブラックボルト"), "bancho", "シュリンクあり")], 21000)
        self.assertNotIn(99999, got.values())
        self.assertNotIn(88888, got.values())

    def test_write_csv_uses_raw_layout_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = sx.write_csv(self.history, Path(tmp) / "sns_raw.csv")
            with path.open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0], [t for _, t in RAW_COLUMNS])
        self.assertEqual(len(rows) - 1, len(self.history))
        self.assertIn("店頭限定（シュリンクあり）", {r[5] for r in rows[1:]})


class AutoOverrideTests(unittest.TestCase):
    """自動採用の取消（第5段階）：load_approved → to_price_records の現在価格から外れ、同じ画像の再処理では
    復活しない。新しい画像（別の sha）の自動採用は使う。"""

    def test_cancelled_auto_price_leaves_current_until_new_image(self):
        import dataclasses
        import json
        import shutil
        from pokemon_box.sns_ocr import review
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)

        def run(name, observations):
            d = tmp / "runs" / name
            d.mkdir(parents=True)
            (d / "observations.json").write_text(json.dumps([dataclasses.asdict(o) for o in observations],
                                                            ensure_ascii=False, default=str), encoding="utf-8")
            return review.assign_ids(observations)

        def current():
            cur, _, _ = sx.to_price_records(sx.load_approved(tmp), now=NOW)
            return [(r.product_name, r.price) for r in cur]

        auto = obs("maison", "ブラックボルト", Condition.SEALED, 20500)
        by_id = run("20261219-100000", [auto])
        self.assertEqual(current(), [("ブラックボルト", 20500)])
        rid = next(iter(by_id))
        review.apply_decisions([review.Decision(rid, review.CANCEL, "鈴木")], by_id, dictionary=None,
                               approved_path=tmp / "approved", now="2026-12-19T11:00:00")
        self.assertEqual(current(), [])
        run("20261219-110000", [auto])                                    # 同じ画像を読み直す
        self.assertEqual(current(), [])
        newer = dataclasses.replace(auto, image_id="fedcba9876543210", price=21000,
                                    posted_at="2026-12-19T12:00:00+09:00")
        run("20261219-120000", [auto, newer])                             # 新しい POP
        self.assertEqual(current(), [("ブラックボルト", 21000)])


if __name__ == "__main__":
    unittest.main()
