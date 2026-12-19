"""SNS 店舗列だけの反映（sns_ocr.publish）と、定期実行（publish_prices）との共存を MemorySheets で試験する。

スプレッドシートには書かない。7店舗（ホムラ・北斎・マサイ・ラウンジ＋メゾン・番長・だるま長野）の
列を持つ layout v3（7日前価格つき）の BOX価格比較 と ワンピBOX価格比較 を使う。
"""
import inspect
import unittest
from datetime import datetime, timedelta, timezone

from pokemon_box.export import ShopRun, product_id, publish_prices
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.models import make_record
from pokemon_box.seven_day import SevenDayLookup, SevenDayRead
from pokemon_box.sheet_schema import (BOX_SPEC, COMPARISON_COLUMNS, LOG_HEADERS, MASTER_HEADERS,
                                      ONE_PIECE_SPEC, SETTINGS_HEADERS, header_index,
                                      is_sheet_owned, product_label, seven_day_key, shop_key)
from pokemon_box.shops import SHOP_FIELDS, SHOPS
from pokemon_box.sns_ocr import export as sx
from pokemon_box.sns_ocr import publish as sp
from pokemon_box.sns_ocr.models import Condition, PriceKind, Review
from pokemon_box.store_order import REQUESTED_ORDER, apply_store_order

from test_sns_export import obs

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 19, 18, 0, tzinfo=JST)
SNS = ("maison", "bancho", "daruma_nagano")
WEB = ("homura", "hokusai", "masai", "lounge")
OP = "テストワンピ"


def pid(name, game="pokemon", kind="box"):
    return product_id(game, kind, name)


def master_row(name, game="pokemon", kind="box"):
    return [name, product_label(game, kind), 45000, "", "確定", "調査済み", pid(name, game, kind),
            name, game, kind, "https://example.com/src", ""]


def workbook(on=WEB + SNS):
    settings = [SETTINGS_HEADERS + ["", "表示順", "発売日が新しい順"]]
    for shop in SHOPS:
        settings.append([shop.label, "ON" if shop.shop_id in on else "OFF", "", "", "", "",
                         0.3, "", "", ""])
    settings += [[], [], LOG_HEADERS[:]]
    client = MemorySheets({
        BOX_SPEC.sheet: [BOX_SPEC.headers_v3[:]],
        ONE_PIECE_SPEC.sheet: [ONE_PIECE_SPEC.headers_v3[:]],
        "商品マスタ": [MASTER_HEADERS[:], master_row("ブラックボルト"), master_row("ホワイトフレア"),
                       master_row(OP, "one_piece")],
        "設定・ログ": settings})
    for spec in (BOX_SPEC, ONE_PIECE_SPEC):
        client.column_counts[spec.sheet] = len(spec.headers_v3)
    return client


def web(shop, name, cond, price, game="pokemon"):
    return make_record(shop_id=shop, raw_name=name, product_name=name, game_type=game,
                       product_type="box", raw_condition=cond, price=price,
                       fetched_at=NOW - timedelta(hours=1), source_url=f"https://{shop}.example/")


def seven_lookup(at=NOW):
    prices = {(pid("ブラックボルト"), "bancho", "シュリンクあり"): 19500,
              (pid("ブラックボルト"), "homura", "シュリンクあり"): 19000}
    return SevenDayLookup(lambda when: SevenDayRead(prices, requests=1), at)


def main_run(client, at=NOW):
    """定期実行と同じ呼び方：SNS 店舗は collector が無いので ShopRun を渡さず、OFF は disabled。"""
    from pokemon_box.sheet_logging import read_layout, store_settings
    layout = read_layout(client)
    disabled = {s.shop_id for s in SHOPS if not store_settings(layout, s.label)["enabled"]}
    runs = [ShopRun("homura", [web("homura", "ブラックボルト", "シュリンクあり", 20000),
                               web("homura", "ホワイトフレア", "シュリンクあり", 15000),
                               web("homura", "ホワイトフレア", "シュリンクなし", 12000)]),
            ShopRun("masai", [web("masai", "ブラックボルト", "シュリンクなし", 16000)])]
    publish_prices(client, runs, disabled=disabled, seven_day=seven_lookup(at), now=at)
    publish_prices(client, [ShopRun("homura", [web("homura", OP, "テープカット", 9000, "one_piece")])],
                   ONE_PIECE_SPEC, disabled=disabled, seven_day=seven_lookup(at), now=at)


def sample():
    return [
        obs("bancho", "ブラックボルト", Condition.SEALED, 21000, raw_condition="黄帯"),
        obs("bancho", "ブラックボルト", Condition.UNSEALED, 17000, raw_condition="赤帯"),
        obs("daruma_nagano", "ホワイトフレア", Condition.SEALED, 15500, posted="",
            pop_date="2026-12-19"),
        obs("maison", "ブラックボルト", Condition.SEALED, 20500),
        obs("maison", OP, Condition.TAPE_CUT, 9500, game="one_piece"),
        # 比較しないもの
        obs("maison", "ホワイトフレア", Condition.SEALED, 99999, pkind=PriceKind.STORE_ONLY),
        obs("maison", "ホワイトフレア", Condition.UNSEALED, 88888,
            posted=(NOW - timedelta(hours=25)).isoformat()),
        obs("bancho", "ホワイトフレア", Condition.SEALED, 77777, review=Review.PENDING),
        obs("daruma_nagano", "ブラックボルト", Condition.UNKNOWN, 66666),
        obs("bancho", "ホワイトフレア", Condition.UNSEALED, 55555, pkind=PriceKind.CARTON,
            kind="carton", product_id=pid("ホワイトフレア")),
    ]


def records(items=None, now=NOW):
    return sx.to_price_records(sample() if items is None else items, now=now)


def cells(client, display, spec=BOX_SPEC):
    rows = client.grids[spec.sheet]
    ix = header_index(rows[0], spec.columns)
    for row in rows[1:]:
        if row and row[ix["display_name"]] == display:
            row = row + [""] * len(rows[0])
            return {key: row[i] for key, i in ix.items()}
    raise KeyError(display)


def non_sns_columns(client, spec=BOX_SPEC):
    """SNS 店舗列・最高値以外の全列（WEB 店舗・7日前価格・当店買取・商品情報）を商品IDごとに。"""
    rows = client.grids[spec.sheet]
    header = [str(h) for h in rows[0]]
    allowed = {spec.columns[k] for k in sp.allowed_keys(spec)}
    keep = [i for i, h in enumerate(header) if h not in allowed]
    pid_col = header.index(spec.columns["product_id"])
    out = {}
    for row in rows[1:]:
        row = list(row) + [""] * len(header)
        if row[pid_col]:
            out[row[pid_col]] = [repr(row[i]) for i in keep]
    return out


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.client = workbook()
        main_run(self.client)
        self.current, self.history, _ = records()

    def test_sns_values_and_per_condition_maximum(self):
        report = sp.publish_sns(self.client, self.current, self.history, now=NOW)
        bb, wf = cells(self.client, "ブラックボルト"), cells(self.client, "ホワイトフレア")
        self.assertEqual((bb["bancho_first_price"], bb["bancho_second_price"],
                          bb["maison_first_price"]), (21000, 17000, 20500))
        self.assertEqual(bb["bancho_first_status"], "success")
        self.assertEqual(bb["bancho_first_raw_condition"], "シュリンクあり")
        self.assertEqual((bb["first_highest"], bb["second_highest"]), (21000, 17000))
        self.assertEqual((wf["daruma_nagano_first_price"], wf["first_highest"]), (15500, 15500))
        self.assertEqual(wf["second_highest"], 12000)   # 期限切れ 88888・カートンは入らない
        flat = [v for row in self.client.grids[BOX_SPEC.sheet][1:] for v in row]
        for banned in (99999, 88888, 77777, 66666, 55555):
            self.assertNotIn(banned, flat)
        self.assertEqual(report["written"], {"番長": 2, "メゾン": 2, "だるま長野": 1})
        op = cells(self.client, OP, ONE_PIECE_SPEC)
        self.assertEqual((op["maison_second_price"], op["second_highest"]), (9500, 9500))

    def test_web_and_sheet_owned_columns_are_byte_identical(self):
        # 当店買取（シートの数式）の列に印を置き、書かれないことも確認する。
        grid = self.client.grids[BOX_SPEC.sheet]
        own = [i for i, h in enumerate(grid[0]) if is_sheet_owned(str(h))]
        self.assertTrue(own)
        for row in grid[1:]:
            row.extend([""] * (len(grid[0]) - len(row)))
            for i in own:
                row[i] = "=数式"
        before = {s.sheet: non_sns_columns(self.client, s) for s in (BOX_SPEC, ONE_PIECE_SPEC)}
        masters = [r[:] for r in self.client.grids["商品マスタ"]]
        settings = [r[:] for r in self.client.grids["設定・ログ"]]
        rows = len(grid)
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        sp.expire_only(self.client, NOW + timedelta(hours=30))
        after = {s.sheet: non_sns_columns(self.client, s) for s in (BOX_SPEC, ONE_PIECE_SPEC)}
        self.assertEqual(before, after)
        self.assertEqual(self.client.grids["商品マスタ"], masters)
        self.assertEqual(self.client.grids["設定・ログ"], settings)   # ON/OFF も変えない
        self.assertEqual(len(self.client.grids[BOX_SPEC.sheet]), rows)  # 行の追加・移動なし

    def test_written_ranges_are_only_sns_and_highest_columns(self):
        calls = []
        original = self.client.batch_update_values

        def spy(data, input_option="RAW"):
            calls.extend(d["range"] for d in data)
            return original(data, input_option)
        self.client.batch_update_values = spy
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        from pokemon_box.memory_sheets import _parse_range
        allowed = {}
        for spec in (BOX_SPEC, ONE_PIECE_SPEC):
            header = [str(h) for h in self.client.grids[spec.sheet][0]]
            allowed[spec.sheet] = {header.index(spec.columns[k]) for k in sp.allowed_keys(spec)}
        self.assertTrue(calls)
        for rng in calls:
            sheet, _, c1, _, c2 = _parse_range(rng)
            self.assertIn(sheet, allowed)
            for c in range(c1, c2 + 1):
                self.assertIn(c, allowed[sheet], rng)

    def test_off_store_is_not_written_and_not_in_maximum(self):
        client = workbook(on=WEB + ("maison", "daruma_nagano"))   # 番長 OFF
        main_run(client)
        report = sp.publish_sns(client, self.current, self.history, now=NOW)
        bb = cells(client, "ブラックボルト")
        self.assertEqual(bb["bancho_first_price"], "")
        self.assertEqual(bb["first_highest"], 20500)
        self.assertEqual(report["off_skipped"], {"番長": 2})

    def test_store_turned_off_later_keeps_cells_but_leaves_maximum(self):
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        settings = self.client.grids["設定・ログ"]
        row = next(r for r in settings if r and r[0] == "番長")
        row[1] = "OFF"
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual(bb["bancho_first_price"], 21000)      # OFF の店舗には書かない
        self.assertEqual(bb["first_highest"], 20500)           # 最高値からは外す
        main_run(self.client)                                  # 定期実行は stale（停止中）にする
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual((bb["bancho_first_status"], bb["first_highest"]), ("stale", 20500))

    def test_expired_input_is_never_written(self):
        report = sp.publish_sns(self.client, self.current, self.history,
                                now=NOW + timedelta(hours=25))
        self.assertEqual(report["written"], {})
        self.assertEqual(report["expired_input"], len(self.current))
        self.assertEqual(cells(self.client, "ブラックボルト")["bancho_first_price"], "")

    def test_expire_only_clears_after_24h_and_recomputes_maximum(self):
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        report = sp.expire_only(self.client, NOW + timedelta(hours=6))
        self.assertEqual(report["cleared"], {})
        self.assertEqual(report["write_ranges"], 0)
        report = sp.expire_only(self.client, NOW + timedelta(hours=17))  # 投稿 10:00 → 翌 11:00 で期限切れ
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual(bb["bancho_first_price"], "")
        self.assertEqual(bb["bancho_first_status"], "unlisted")
        self.assertEqual(bb["bancho_first_issue"], sp.EXPIRED_ISSUE)
        self.assertEqual(bb["bancho_first_source_url"], "sns-pop:0123456789abcdef#r1c1")  # 出所は残す
        self.assertEqual((bb["first_highest"], bb["second_highest"]), (20000, 16000))
        # だるま長野（POP日付のみ＝00:00 から数える）も同じ時点で期限切れ
        self.assertEqual(report["cleared"], {"番長": 2, "メゾン": 2, "だるま長野": 1})
        self.assertEqual(cells(self.client, "ホワイトフレア")["daruma_nagano_first_price"], "")
        self.assertEqual(cells(self.client, "ホワイトフレア")["first_highest"], 15000)

    def test_withdrawn_or_corrected_price_is_cleared_on_next_publish(self):
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        keep = [r for r in self.current if not (r.shop_id == "bancho" and r.price == 21000)]
        report = sp.publish_sns(self.client, keep, self.history, now=NOW + timedelta(minutes=5))
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual(bb["bancho_first_price"], "")
        self.assertEqual(bb["bancho_first_issue"], sp.NO_CURRENT_ISSUE)
        self.assertEqual(bb["first_highest"], 20500)
        self.assertEqual(report["cleared"], {"番長": 1})
        # 訂正：同じ商品の新しい価格は上書き
        fixed = sx.to_price_records([obs("bancho", "ブラックボルト", Condition.SEALED, 20800,
                                         posted="2026-12-19T12:00:00+09:00")], now=NOW)[0]
        sp.publish_sns(self.client, keep + fixed, self.history, now=NOW)
        self.assertEqual(cells(self.client, "ブラックボルト")["first_highest"], 20800)

    def test_same_cell_twice_is_not_guessed(self):
        a = sx.to_price_records([obs("bancho", "ブラックボルト", Condition.SEALED, 21000)], now=NOW)[0]
        b = sx.to_price_records([obs("bancho", "ブラックボルト", Condition.SEALED, 22000)], now=NOW)[0]
        report = sp.publish_sns(self.client, a + b, [], now=NOW)
        self.assertEqual(cells(self.client, "ブラックボルト")["bancho_first_price"], "")
        self.assertTrue(report["ambiguous"])

    def test_web_records_are_rejected(self):
        report = sp.publish_sns(self.client, [web("homura", "ブラックボルト", "シュリンクあり", 1)],
                                [], now=NOW)
        self.assertEqual(report["rejected"], ["homura: SNS店舗ではない"])
        self.assertEqual(cells(self.client, "ブラックボルト")["homura_first_price"], 20000)

    def test_master_join_and_no_new_rows(self):
        # 商品マスタにあるが比較表にまだ行の無い商品：行は追加せず報告だけ
        self.client.grids["商品マスタ"].append(master_row("新商品テスト"))
        cur, hist, _ = records([obs("bancho", "新商品テスト", Condition.SEALED, 30000)])
        rows = len(self.client.grids[BOX_SPEC.sheet])
        report = sp.publish_sns(self.client, cur, hist, now=NOW)
        self.assertEqual(report["no_row"], ["番長: 新商品テスト"])
        self.assertEqual(len(self.client.grids[BOX_SPEC.sheet]), rows)
        # 商品ID が商品マスタの名前と一致しない観測は current に入らない（export 側の照合）
        cur, _, skipped = records([obs("bancho", "ブラックボルト", Condition.SEALED, 30000,
                                       product_id=pid("ホワイトフレア"))])
        self.assertEqual(cur, [])
        self.assertEqual(skipped[0][1], sx.ID_MISMATCH)


class CoexistenceTests(unittest.TestCase):
    """SNS の反映は定期実行（WEB 4店舗）で消えず、定期実行も SNS 価格を最高値に含める。"""

    def setUp(self):
        self.client = workbook()
        main_run(self.client)
        self.current, self.history, _ = records()
        sp.publish_sns(self.client, self.current, self.history, now=NOW)

    def test_main_run_keeps_sns_cells(self):
        before = cells(self.client, "ブラックボルト")
        main_run(self.client, NOW + timedelta(hours=1))
        after = cells(self.client, "ブラックボルト")
        for shop in SNS:
            for p in ("first", "second"):
                for f in SHOP_FIELDS:
                    key = shop_key(shop, p, f)
                    self.assertEqual(before[key], after[key], key)
        self.assertEqual(after["first_highest"], 21000)   # 定期実行も SNS を含めて計算

    def test_seven_day_price_of_sns_store_comes_from_history(self):
        header = [str(h) for h in self.client.grids[BOX_SPEC.sheet][0]]
        col = header.index(BOX_SPEC.seven_day_columns[seven_day_key("bancho", "first")])
        row = next(r for r in self.client.grids[BOX_SPEC.sheet][1:] if r[0] == "ブラックボルト")
        self.assertEqual(row[col], 19500)   # 定期実行が書いた値を SNS 反映は変えない

    def test_store_display_order(self):
        self.assertTrue(set(SNS) <= set(REQUESTED_ORDER))
        result = apply_store_order(self.client, BOX_SPEC, REQUESTED_ORDER)
        self.assertTrue(result["changed"])
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual((bb["bancho_first_price"], bb["first_highest"]), (21000, 21000))
        # 並べ替え後も見出しで列を探すので、SNS 反映・期限切れ処理は正しい列に書く
        sp.expire_only(self.client, NOW + timedelta(hours=17))
        bb = cells(self.client, "ブラックボルト")
        self.assertEqual((bb["bancho_first_price"], bb["first_highest"]), ("", 20000))

    def test_history_rows_are_in_memory_and_split_from_current(self):
        run = {"run_id": "local-sns", "run_attempt": 1, "mode": "publish", "trigger": "test"}
        report = sp.publish_sns(self.client, self.current, self.history, now=NOW, run=run)
        observations = report["history"]["observations"]
        self.assertEqual(len(observations), len(self.history))
        comparable = {(o["store_id"], o["price"]) for o in observations if o["comparable"] == 1}
        self.assertEqual(comparable, {(r.shop_id, r.price) for r in self.current})
        self.assertIn(88888, {o["raw_price"] for o in observations})   # 期限切れは履歴だけ

    def test_store_rows_update_is_opt_in_and_never_touches_on_off(self):
        settings = [r[:] for r in self.client.grids["設定・ログ"]]
        sp.publish_sns(self.client, self.current, self.history, now=NOW)
        self.assertEqual(self.client.grids["設定・ログ"], settings)
        report = sp.publish_sns(self.client, self.current, self.history, now=NOW,
                                update_store_rows=True)
        self.assertEqual(sorted(report["store_rows"]), ["だるま長野", "メゾン", "番長"])
        after = self.client.grids["設定・ログ"]
        head = settings[0]
        for before_row, after_row in zip(settings, after):
            for i, (b, a) in enumerate(zip(before_row, after_row)):
                if b != a:
                    self.assertIn(head[i], ("最終更新日時", "取得状態"))
        bancho = next(r for r in after if r and r[0] == "番長")
        self.assertEqual(bancho[head.index("最終更新日時")], "2026-12-19 10:00")
        self.assertEqual(bancho[head.index("取得ON/OFF")], "ON")

    def test_no_median(self):
        header = self.client.grids[BOX_SPEC.sheet][0]
        self.assertFalse([h for h in header if "中央値" in str(h)])
        self.assertFalse([k for k in COMPARISON_COLUMNS if "median" in k])
        self.assertNotIn("median", inspect.getsource(sp))
        self.assertNotIn("中央値を", inspect.getsource(sp))


if __name__ == "__main__":
    unittest.main()
