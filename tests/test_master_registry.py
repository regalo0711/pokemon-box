import unittest
from datetime import datetime, timezone

from pokemon_box.export import product_id
from pokemon_box.master_registry import (REVIEW_HEADERS, apply_in_memory, auto_register_enabled,
                                         edition_words, normalize_url, plan, series_code)
from pokemon_box.sheet_schema import MASTER_COLUMNS, MASTER_HEADERS

NOW = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)


def row(display, game, kind, normalized=None, *, aliases="", url="", official="", notes="",
        status="確定", date=""):
    normalized = normalized or display.casefold()
    labels = {("pokemon", "box"): "ポケカBOX", ("pokemon", "special_set"): "ポケカスペシャルセット",
              ("one_piece", "box"): "ワンピースBOX"}
    values = {"display_name": display, "product_label": labels[(game, kind)],
              "release_date": date, "aliases": aliases, "registration_status": status,
              "notes": notes, "product_id": product_id(game, kind, normalized),
              "normalized_name": normalized, "game_type": game, "product_type": kind,
              "release_source_url": url, "official_name": official}
    return [values[k] for k in MASTER_COLUMNS]


def master():
    return [list(MASTER_HEADERS),
            row("ムニキスゼロ", "pokemon", "box"),
            row("MEGAドリームex", "pokemon", "box", "メガドリームex", aliases="メガドリームex\nメガドリーム"),
            row("ROMANCE DAWN【OP-01】", "one_piece", "box", "op-01",
                aliases="ロマンスドーン\nOP01", notes="型番 OP-01。",
                url="https://www.onepiece-cardgame.com/products/boosters/op01.php",
                official="ブースターパック ROMANCE DAWN【OP-01】"),
            row("頂上決戦【OP-02】", "one_piece", "box", "op-02", notes="型番 OP-02。"),
            row("30th FUTURISTIC BOX", "pokemon", "special_set",
                notes="JAN: 4521329463872。",
                url="https://www.30th.pokemon-card.com/product/furbox ; "
                    "https://www.pokemoncenter-online.com/4521329463872.html"),
            row("第1弾 拡張パック", "pokemon", "box", "第1弾 拡張パック")]


def official(name, short, category="box", game="pokemon", **kw):
    rec = {"official_name": name, "short_name": short, "game": game,
           "product_type": "box", "category": category, "series_code": None,
           "release_date": "2027-01-23", "release_date_status": "確定", "jan_code": None,
           "official_url": f"https://www.pokemon-card.com/products/{short}.html",
           "first_seen": "2026-12-13T14:00:00+09:00", "last_checked": "2026-12-13T14:00:00+09:00",
           "raw_category_label": "拡張パック"}
    rec.update(kw)
    return rec


def listing(shop, raw, name, category="対象BOX", group="first", note=""):
    return {"shop_id": shop, "raw_name": raw, "product_name": name, "category": category,
            "price_group": group, "fetched_at": "2026-12-12T08:00:00+00:00", "note": note,
            "raw_price": 12345, "status": "success" if group else ""}


def outcomes(result):
    return {k: [d["short_name"] or d["official_name"] for d in v]
            for k, v in result["official"].items() if v}


class KillSwitchTest(unittest.TestCase):
    def test_off_unless_exactly_on(self):
        self.assertFalse(auto_register_enabled(None))
        self.assertFalse(auto_register_enabled(["表示順", "商品名順"]))
        self.assertFalse(auto_register_enabled(["商品マスタ自動登録"]))
        self.assertFalse(auto_register_enabled(["商品マスタ自動登録", "OFF"]))
        self.assertFalse(auto_register_enabled(["商品マスタ自動登録", "はい"]))
        self.assertFalse(auto_register_enabled(["商品マスタ自動登録", "ON", "商品マスタ自動登録", "ON"]))
        self.assertTrue(auto_register_enabled(["表示順", "x", "商品マスタ自動登録", "ON"]))
        for near in (" on ", "on", "On", " ON", "ON ", "ＯＮ"):  # exactly ON only (M8)
            self.assertFalse(auto_register_enabled(["商品マスタ自動登録", near]), near)

    def test_off_plans_rows_but_writes_nothing(self):
        recs = [official("拡張パック「ニューワールド」", "ニューワールド")]
        off = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(len(off["master_appends"]), 1)
        self.assertEqual(off["writes"], [])
        self.assertTrue(all(r["確認状態"].startswith("自動登録OFF") for r in off["review_rows"]))
        on = plan(master(), official_records=recs, enabled=True, now=NOW)
        self.assertEqual(len(on["writes"]), 1)
        self.assertEqual(on["writes"][0]["range"], "'商品マスタ'!A8:L8")


class OfficialMatchingTest(unittest.TestCase):
    def test_new_product_row_and_deterministic_id(self):
        result = plan(master(), official_records=[official("拡張パック「ニューワールド」", "ニューワールド")],
                      now=NOW)
        values = result["master_appends"][0]["values"]
        r = dict(zip(MASTER_COLUMNS, values))
        self.assertEqual(r["product_id"], product_id("pokemon", "box", "ニューワールド"))
        self.assertEqual(r["registration_status"], "確定")
        self.assertEqual(r["display_name"], "ニューワールド")
        self.assertIsInstance(r["release_date"], int)  # Sheets serial, as master_import writes
        self.assertEqual(r["official_name"], "拡張パック「ニューワールド」")

    def test_idempotent_same_input_twice(self):
        recs = [official("拡張パック「ニューワールド」", "ニューワールド"),
                official("ブースターパック 新世界【OP-19】", "新世界", "one_piece_box", "one_piece",
                         series_code="OP-19",
                         official_url="https://www.onepiece-cardgame.com/products/op19.html")]
        stores = [listing("masai", "新世界【OP-19】", "op-19", "ワンピースBOX"),
                  listing("homura", "【BOX】ニューワールド 拡張パック", "ニューワールド 拡張パック")]
        first = plan(master(), official_records=recs, listings=stores, enabled=True, now=NOW)
        self.assertEqual(len(first["master_appends"]), 2)
        again = plan(master(), official_records=recs, listings=stores, enabled=True, now=NOW)
        self.assertEqual(first, again)
        after = apply_in_memory(master(), first)
        second = plan(after, official_records=recs, listings=stores, enabled=True, now=NOW)
        self.assertEqual(second["master_appends"], [])
        self.assertEqual(second["alias_updates"], [])
        self.assertEqual(second["writes"], [])
        self.assertEqual(len(second["official"]["existing"]), 2)
        self.assertEqual(second["store"]["unmatched"], [])
        ids = [r[6] for r in after[1:]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_duplicate_record_in_one_batch(self):
        rec = official("拡張パック「ニューワールド」", "ニューワールド")
        result = plan(master(), official_records=[rec, dict(rec)], now=NOW)
        self.assertEqual(len(result["master_appends"]), 1)
        self.assertEqual(len(result["official"]["duplicate"]), 1)

    def test_reprint_wording_and_url_change_do_not_create_a_product(self):
        recs = [
            # reprint of OP-01 with a new URL and wording: series code decides
            official("ブースターパック ROMANCE DAWN（再販）【OP-01】", "ROMANCE DAWN（再販）",
                     "one_piece_box", "one_piece", series_code="OP-01",
                     official_url="https://www.onepiece-cardgame.com/products/op01_re.html"),
            # same official URL (scheme/www/trailing slash differ), new wording
            official("ポケモンカードゲーム MEGA 30th CELEBRATION FUTURISTIC BOX", "FUTURISTIC BOX 30th",
                     "pokemon_sets", official_url="http://30th.pokemon-card.com/product/furbox/"),
            # wording change only: series words stripped by the loose key
            official("ポケモンカードゲーム MEGA 拡張パック「ムニキスゼロ」", "ムニキスゼロ 再販"),
        ]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["official"]["existing"]), 3, outcomes(result))

    def test_jan_identifies_the_product(self):
        rec = official("新しい名前のBOX", "新しい名前のBOX", "pokemon_sets", jan_code="4521329463872",
                       official_url="https://example.com/x")
        result = plan(master(), official_records=[rec], now=NOW)
        self.assertEqual(result["official"]["existing"][0]["product_id"],
                         product_id("pokemon", "special_set", "30th futuristic box"))

    def test_limited_edition_is_not_merged(self):
        recs = [official("拡張パック「ムニキスゼロ」 限定版", "ムニキスゼロ 限定版")]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["official"]["needs_review"]), 1, outcomes(result))

    def test_same_series_code_different_edition_goes_to_review(self):
        rec = official("ブースターパック ROMANCE DAWN【OP-01】 プレミアムセット", "ROMANCE DAWN プレミアムセット",
                       "one_piece_box", "one_piece", series_code="OP-01")
        result = plan(master(), official_records=[rec], now=NOW)
        self.assertEqual(len(result["official"]["needs_review"]), 1, outcomes(result))
        self.assertEqual(result["master_appends"], [])

    def test_conflicting_strong_keys_go_to_review(self):
        rec = official("ブースターパック 頂上決戦【OP-02】", "頂上決戦", "one_piece_box", "one_piece",
                       series_code="OP-02",
                       official_url="https://www.onepiece-cardgame.com/products/boosters/op01.php")
        result = plan(master(), official_records=[rec], now=NOW)
        self.assertIn("別々", result["official"]["needs_review"][0]["reason"])

    def test_unknown_release_date_stays_blank_and_unreleased_registers(self):
        recs = [official("拡張パック「ミライ」", "ミライ", release_date=None, release_date_status="未定",
                         series_code="M9")]
        # Undated: reviewed, unless the operator approved its series code.
        reviewed = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(reviewed["master_appends"], [])
        self.assertIn("発売日が未定", reviewed["official"]["needs_review"][0]["reason"])
        result = plan(master(), official_records=recs, now=NOW, approved_codes=["M9"])
        r = dict(zip(MASTER_COLUMNS, result["master_appends"][0]["values"]))
        self.assertEqual(r["release_date"], "")
        self.assertIn("発売日は空欄", r["notes"])
        bad = plan(master(), official_records=[official("拡張パック「ミライ」", "ミライ",
                                                         release_date="2027-13-40")], now=NOW)
        self.assertEqual(bad["master_appends"], [])
        self.assertEqual(len(bad["official"]["needs_review"]), 1)

    def test_misclassification_guards(self):
        recs = [
            official("拡張パック「カートン」 1カートン", "ニュー 1カートン"),          # carton in BOX
            official("スタートデッキ ニュー", "スタートデッキ ニュー"),              # deck in BOX
            official("ブースターパック X【OP-30】", "X", "one_piece_box", "pokemon",  # game mismatch
                     series_code="OP-30"),
            official("ブースターパック Y", "Y", "one_piece_box", "one_piece"),       # no series code
            official("拡張パック「ムニキスゼロ」", "ムニキスゼロ", None),               # excluded but known
            official("ポケモンカード 1パック", "1パック", None),                       # plain exclusion
            official("スペシャルセット「ニュー」", "ニュー スペシャルセット", "pokemon_sets"),  # fine
        ]
        result = plan(master(), official_records=recs, now=NOW)
        review = result["official"]["needs_review"]
        self.assertEqual(len(review), 5, outcomes(result))
        self.assertEqual(len(result["official"]["excluded"]), 1)
        self.assertEqual(len(result["official"]["auto_register"]), 1)

    def test_same_name_in_another_kind_is_reviewed(self):
        rec = official("ムニキスゼロ", "ムニキスゼロ", "pokemon_sets")
        result = plan(master(), official_records=[rec], now=NOW)
        self.assertIn("別の商品区分", result["official"]["needs_review"][0]["reason"])

    def test_near_duplicate_new_names_are_reviewed(self):
        recs = [official("拡張パック「ムニキスゼロ2」", "ムニキスゼロ2")]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertIn("似た名前", result["official"]["needs_review"][0]["reason"])
        batch = [official("拡張パック「アルファ」", "アルファ"),
                 official("拡張パック「アルファ」", "アルファ", official_url="https://x/other")]
        result = plan(master(), official_records=batch, now=NOW)
        self.assertEqual(result["master_appends"], [])

    def test_interim_record_without_category_uses_scope(self):
        rec = official("ブースターパック 応答せよ【OP-19】", "応答せよ【OP-19】", game="one_piece",
                       series_code="OP-19", scope="in_scope")
        del rec["category"]
        result = plan(master(), official_records=[rec], now=NOW)
        r = dict(zip(MASTER_COLUMNS, result["master_appends"][0]["values"]))
        self.assertEqual((r["display_name"], r["normalized_name"]), ("応答せよ【OP-19】", "op-19"))
        rec2 = dict(rec, scope="ambiguous", scope_reason="PEB")
        self.assertEqual(len(plan(master(), official_records=[rec2], now=NOW)
                             ["official"]["needs_review"]), 1)


class VariantGuardTest(unittest.TestCase):
    def test_shared_official_page_does_not_identify_variants(self):
        url = "https://www.pokemon-card.com/ex/starter/"
        rows = master() + [row("スターターセットMEGA メガゲンガーex", "pokemon", "special_set", url=url)]
        recs = [official("スターターセットMEGA メガゲンガーex", "スターターセットMEGA メガゲンガーex",
                         "pokemon_sets", official_url=url),
                official("スターターセットMEGA メガディアンシーex", "スターターセットMEGA メガディアンシーex",
                         "pokemon_sets", official_url=url)]
        result = plan(rows, official_records=recs, now=NOW)
        self.assertEqual(len(result["official"]["existing"]), 1)   # by exact name
        self.assertEqual(result["official"]["existing"][0]["short_name"],
                         "スターターセットMEGA メガゲンガーex")
        self.assertEqual(len(result["official"]["auto_register"]), 1)

    def test_many_official_products_to_one_existing_row_are_reviewed(self):
        rows = master() + [row("プレミアムトレーナーボックスMEGA", "pokemon", "special_set",
                               aliases="プレミアムトレーナーボックス")]
        recs = [official("プレミアムトレーナーボックス ソード&シールド", "プレミアムトレーナーボックス ソード&シールド",
                         "pokemon_sets"),
                official("「プレミアムトレーナーボックス」", "プレミアムトレーナーボックス", "pokemon_sets")]
        result = plan(rows, official_records=recs, now=NOW)
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["official"]["needs_review"]), 2, outcomes(result))
        single = plan(rows, official_records=recs[:1], now=NOW)
        self.assertIn("シリーズ名が異なる", single["official"]["needs_review"][0]["reason"])

    def test_reprint_listed_twice_stays_existing(self):
        recs = [official("拡張パック「ムニキスゼロ」", "ムニキスゼロ"),
                official("拡張パック「ムニキスゼロ」（再販）", "ムニキスゼロ（再販）",
                         official_url="https://www.pokemon-card.com/products/re.html")]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(len(result["official"]["existing"]), 2, outcomes(result))


class BackCatalogueTest(unittest.TestCase):
    def test_old_product_is_registered_only_when_a_store_lists_it(self):
        old = official("拡張パック「ムカシノハコ」", "ムカシノハコ", release_date="2015-03-14")
        result = plan(master(), official_records=[old], now=NOW)
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["official"]["not_listed"]), 1)
        listed = plan(master(), official_records=[old],
                      listings=[listing("lounge", "ムカシノハコ", "ムカシノハコ")], now=NOW)
        self.assertEqual(len(listed["master_appends"]), 1)
        self.assertEqual(listed["store"]["unmatched"][0]["result"], "照合可能（新商品の行で一致）")

    def test_short_name_that_drops_the_set_form_is_reviewed(self):
        recs = [official("スペシャルセット「ネッコアラ」", "ネッコアラ", "pokemon_sets"),
                official("スターターセット「炎のブースターGX」", "炎のブースターGX", "pokemon_sets")]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["official"]["needs_review"]), 2)


class StoreSideTest(unittest.TestCase):
    def test_unmatched_reasons_without_official(self):
        stores = [listing("homura", "【BOX】ムニキスゼロ", "ムニキスゼロ"),
                  listing("lounge", "第1弾 拡張パック", "第1弾 拡張パック"),
                  listing("lounge", "第1弾", "第1弾"),
                  listing("masai", "ニューワールド", "ニューワールド"),
                  listing("masai", "ニューワールド", "ニューワールド", group="second"),
                  listing("lounge", "パック", "パック", "パック", "", "パック（BOX単位ではない）")]
        result = plan(master(), listings=stores, now=NOW)
        store = result["store"]
        self.assertEqual(store["matched"], 2)
        reasons = {e["raw_name"]: e["reason"] for e in store["unmatched"]}
        self.assertEqual(len(store["unmatched"]), 2)  # duplicate group listing counted once
        self.assertIn("汎用的", reasons["第1弾"])
        self.assertEqual(reasons["ニューワールド"], "商品マスタに該当なし")
        self.assertEqual(sum(store["excluded"].values()), 1)
        self.assertEqual(result["alias_updates"], [])
        self.assertEqual(set(result["review_rows"][0]), set(REVIEW_HEADERS))

    def test_official_identifies_store_listing_alias_to_existing(self):
        stores = [listing("masai", "ROMANCE DAWN 新装版【OP-01】", "romance dawn 新装版【op-01】",
                          "ワンピースBOX")]
        recs = [official("ブースターパック ROMANCE DAWN【OP-01】", "ROMANCE DAWN", "one_piece_box",
                         "one_piece", series_code="OP-01",
                         official_url="https://www.onepiece-cardgame.com/products/boosters/op01.php")]
        result = plan(master(), official_records=recs, listings=stores, enabled=True, now=NOW)
        self.assertEqual(len(result["alias_updates"]), 1)
        update = result["alias_updates"][0]
        self.assertEqual(update["range"], "'商品マスタ'!D4")
        self.assertTrue(update["after"].startswith(update["before"] + "\n"))
        self.assertEqual(result["master_appends"], [])

    def test_store_names_with_states_or_variants_never_become_aliases(self):
        recs = [official("拡張パック「ニューワールド」", "ニューワールド")]
        for raw in ("ニューワールド シュリンクなし", "ニューワールド 輸送箱未開封",
                    "ニューワールド 2BOX", "ニューワールド 限定版", "ニューワールド 店舗オリジナル"):
            with self.subTest(raw=raw):
                result = plan(master(), official_records=recs,
                              listings=[listing("homura", raw, raw.casefold())], now=NOW)
                self.assertEqual(result["alias_updates"], [])
                r = dict(zip(MASTER_COLUMNS, result["master_appends"][0]["values"]))
                self.assertEqual(r["aliases"], "")

    def test_alias_conflicting_with_another_product_is_refused(self):
        # Two products share the loose key ムニキスゼロ, so the listing is
        # ambiguous; the official record names one of them, but the alias would
        # still fit the other: refused, kept for review.
        rows = master() + [row("Zセット", "pokemon", "box", "zセット", aliases="ムニキス ゼロ")]
        stores = [listing("homura", "ムニキス・ゼロ", "ムニキス・ゼロ")]
        recs = [official("拡張パック「ムニキスゼロ」", "ムニキスゼロ")]
        result = plan(rows, official_records=recs, listings=stores, now=NOW)
        self.assertIn("複数", result["store"]["unmatched"][0]["reason"])
        self.assertEqual(result["alias_updates"], [])
        self.assertIn("衝突", result["store"]["unmatched"][0]["reason"])

    def test_new_official_product_takes_store_name_as_alias(self):
        stores = [listing("homura", "【BOX】ニューワールド ex", "ニューワールドex")]
        recs = [official("拡張パック「ニューワールドex」", "ニューワールド ex")]
        result = plan(master(), official_records=recs, listings=stores, enabled=True, now=NOW)
        r = dict(zip(MASTER_COLUMNS, result["master_appends"][0]["values"]))
        self.assertEqual(r["aliases"], "ニューワールドex")
        rows = [x for x in result["review_rows"] if x["店舗名"] == "ホムラ"]
        self.assertEqual(rows[0]["確認状態"], "自動登録予定")

    def test_price_never_decides(self):
        recs = [official("拡張パック「ニューワールド」", "ニューワールド")]
        a = listing("homura", "ニューワールド", "ニューワールド")
        b = dict(a, raw_price=99999999)
        self.assertEqual(plan(master(), official_records=recs, listings=[a], now=NOW),
                         plan(master(), official_records=recs, listings=[b], now=NOW))

    def test_ambiguous_official_match_keeps_listing_for_review(self):
        recs = [official("拡張パック「アルファ」", "アルファ"),
                official("拡張パック「アルファ」", "アルファ", official_url="https://x/2")]
        result = plan(master(), official_records=recs,
                      listings=[listing("homura", "アルファ", "アルファ")], now=NOW)
        self.assertEqual(result["alias_updates"], [])
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["store"]["unmatched"]), 1)


class ReleaseDatePolicyTest(unittest.TestCase):
    """発売日 of existing products: filled when blank, followed when the
    official date changes only while it still equals what this program wrote,
    never over a hand-typed value; identified by 型番/URL only."""

    def rec(self, date, **kw):
        return official("ブースターパック 頂上決戦【OP-02】", "頂上決戦【OP-02】", "one_piece_box",
                        "one_piece", series_code="OP-02", release_date=date,
                        official_url="https://www.onepiece-cardgame.com/products/op02.html", **kw)

    def run_plan(self, rows, date, **kw):
        return plan(rows, official_records=[self.rec(date, **kw)], enabled=True, now=NOW)

    def test_blank_date_is_filled_with_a_note_token(self):
        result = self.run_plan(master(), "2022-11-04")
        (u,) = result["date_updates"]
        self.assertEqual((u["before"], u["after"], u["reason"]), ("", "2022/11/04", "空欄を補完"))
        self.assertEqual(len(result["writes"]), 2)
        after = apply_in_memory(master(), result)
        r = dict(zip(MASTER_COLUMNS, after[4]))
        self.assertIsInstance(r["release_date"], int)
        self.assertIn("公式発売日 2022/11/04", r["notes"])
        again = self.run_plan(after, "2022-11-04")
        self.assertEqual((again["date_updates"], again["date_conflicts"], again["writes"]), ([], [], []))
        # The official date moves: the value this program wrote follows it.
        moved = self.run_plan(after, "2022-11-11")
        (u,) = moved["date_updates"]
        self.assertEqual(u["reason"], "公式の発売日が変更")
        r = dict(zip(MASTER_COLUMNS, apply_in_memory(after, moved)[4]))
        self.assertIn("公式発売日 2022/11/11", r["notes"])
        self.assertNotIn("2022/11/04", r["notes"])

    def test_hand_typed_date_is_never_overwritten(self):
        rows = master()
        rows[4][MASTER_HEADERS.index("発売日")] = "2022/11/05"
        result = self.run_plan(rows, "2022-11-04")
        self.assertEqual(result["date_updates"], [])
        (c,) = result["date_conflicts"]
        self.assertIn("手入力を優先", c["reason"])
        rows[4][MASTER_HEADERS.index("発売日")] = "未定"
        self.assertEqual(self.run_plan(rows, "2022-11-04")["date_updates"], [])

    def test_unconfirmed_official_date_or_name_only_match_changes_nothing(self):
        self.assertEqual(self.run_plan(master(), "2022-11-04", release_date_status="未定")
                         ["date_updates"], [])
        result = plan(master(), official_records=[official("拡張パック「ムニキスゼロ」", "ムニキスゼロ")],
                      enabled=True, now=NOW)
        self.assertEqual(result["official"]["existing"][0]["product_id"],
                         product_id("pokemon", "box", "ムニキスゼロ"))
        self.assertEqual(result["date_updates"], [])

    def test_off_writes_no_dates(self):
        result = plan(master(), official_records=[self.rec("2022-11-04")], now=NOW)
        self.assertEqual(len(result["date_updates"]), 1)
        self.assertEqual(result["writes"], [])


class RecencyTest(unittest.TestCase):
    def test_parser_past_flag_keeps_old_products_out(self):
        for flag in ({"recency": "past"}, {"is_past": True}, {"period": "過去"}):
            rec = official("拡張パック「ニューワールド」", "ニューワールド", release_date=None,
                           release_date_status="不明", **flag)
            result = plan(master(), official_records=[rec], enabled=True, now=NOW)
            self.assertEqual(outcomes(result), {"not_listed": ["ニューワールド"]}, flag)
        # A store listing still brings it in.
        rec = official("拡張パック「ニューワールド」", "ニューワールド", recency="past")
        result = plan(master(), official_records=[rec], enabled=True, now=NOW,
                      listings=[listing("homura", "ニューワールド", "ニューワールド")])
        self.assertEqual(outcomes(result), {"auto_register": ["ニューワールド"]})

    def test_unknown_release_date_is_registered_blank_once_approved(self):
        rec = official("ブースターパック 新世界【OP-30】", "新世界【OP-30】", "one_piece_box", "one_piece",
                       series_code="OP-30", release_date=None, release_date_status="未定",
                       official_url="https://www.onepiece-cardgame.com/products/op30.html")
        self.assertEqual(outcomes(plan(master(), official_records=[rec], enabled=True, now=NOW)),
                         {"needs_review": ["新世界【OP-30】"]})
        result = plan(master(), official_records=[rec], enabled=True, now=NOW,
                      approved_codes=["OP-30"])
        r = dict(zip(MASTER_COLUMNS, result["master_appends"][0]["values"]))
        self.assertEqual(r["release_date"], "")
        self.assertIn("発売日は空欄", r["notes"])
        self.assertNotIn("公式発売日", r["notes"])


class PastVsNewPolicyTest(unittest.TestCase):
    """The parser's ``registration`` decides; the same rule applies without it."""

    def op(self, code, name, date, **kw):
        return official(f"ブースターパック {name}【{code}】", f"{name}【{code}】", "one_piece_box",
                        "one_piece", series_code=code, release_date=date,
                        official_url=f"https://www.onepiece-cardgame.com/products/{code.lower()}.html",
                        **kw)

    def test_windows_without_parser_decision(self):
        recs = [self.op("OP-30", "未来", "2027-02-27"),       # upcoming -> auto
                self.op("OP-29", "最近", "2026-11-01"),       # recent -> review
                self.op("OP-28", "昔", "2025-01-01")]         # past -> not listed
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(outcomes(result), {"auto_register": ["未来【OP-30】"],
                                            "needs_review": ["最近【OP-29】"],
                                            "not_listed": ["昔【OP-28】"]})

    def test_parser_decision_wins(self):
        rec = self.op("OP-30", "未来", "2027-02-27",
                      registration={"action": "review", "reason": "新しい型番系列（X）の最初の商品"})
        result = plan(master(), official_records=[rec], now=NOW)
        self.assertEqual(result["official"]["needs_review"][0]["reason"],
                         "新しい型番系列（X）の最初の商品")
        rec = self.op("OP-30", "未来", "2027-02-27", registration={"action": "auto", "reason": "x"})
        self.assertEqual(outcomes(plan(master(), official_records=[rec], now=NOW)),
                         {"auto_register": ["未来【OP-30】"]})
        # A parser auto for a product released long ago is checked by the
        # one recent rule here (released > RECENT_AUTO_DAYS ago → review).
        rec = self.op("OP-28", "昔", "2025-01-01", registration={"action": "auto", "reason": "x"},
                      release_date_status="確定")
        result = plan(master(), official_records=[rec], now=NOW)
        self.assertEqual(outcomes(result), {"needs_review": ["昔【OP-28】"]})
        self.assertIn("30日以内のみ", result["official"]["needs_review"][0]["reason"])

    def test_unknown_condition_listing_neither_registers_nor_becomes_an_alias(self):
        rec = official("拡張パック「ニューワールド」", "ニューワールド", recency="past")
        unknown = listing("homura", "ニューワールド（状態不明）", "ニューワールド", group="",
                          note="状態不明")
        result = plan(master(), official_records=[rec], listings=[unknown], enabled=True, now=NOW)
        self.assertEqual(outcomes(result), {"not_listed": ["ニューワールド"]})
        self.assertEqual((result["alias_updates"], result["writes"]), ([], []))

    def test_pokemon_policy_values(self):
        def rec(name, policy, date="2025-01-01"):
            return official(f"拡張パック「{name}」", name, release_date=date, policy=policy,
                            policy_reason=f"理由 {policy}")
        recs = [rec("アップ", "auto_register", "2027-01-01"), rec("リセント", "review", "2026-11-01"),
                rec("ストア", "store_listed"), rec("オフィシャル", "official_only")]
        stores = [listing("homura", "オフィシャル", "オフィシャル")]
        result = plan(master(), official_records=recs, listings=stores, now=NOW)
        self.assertEqual(outcomes(result), {"auto_register": ["アップ", "ストア"],
                                            "needs_review": ["リセント"],
                                            "not_listed": ["オフィシャル"]})
        self.assertEqual(result["official"]["needs_review"][0]["reason"], "理由 review")

    # --- the one recent rule (recent_auto_problem) in the planner ----------------
    def recent(self, code, name, day="2026-12-03", **kw):
        kw.setdefault("release_date_status", "確定")
        return self.op(code, name, day, **kw)

    def test_first_seen_ten_days_after_release_is_auto(self):
        # 2026-12-03 release, the official fetch failed until 2026-12-13.
        for given in ({}, {"registration": {"action": "auto", "reason": "parser"}}):
            result = plan(master(), official_records=[self.recent("OP-15", "夜明け", **given)],
                          now=NOW, enabled=True)
            self.assertEqual(outcomes(result), {"auto_register": ["夜明け【OP-15】"]}, given)
            self.assertEqual(len(result["master_appends"]), 1)
            self.assertEqual(result["official"]["auto_register"][0]["method"], "新規（発売後の検知）")

    def test_recent_rule_review_branches(self):
        cases = {
            "31日前": self.recent("OP-15", "夜明け", "2026-11-12"),
            "未定": self.recent("OP-15", "夜明け", "", release_date_status="未定"),
            "新しい型番系列（PEB）": self.recent("PEB-01", "夢の一枚"),
            "取得が不完全": self.recent("OP-15", "夜明け", fetch_incomplete=True),
        }
        for want, rec in cases.items():
            result = plan(master(), official_records=[rec], now=NOW)
            self.assertEqual(list(outcomes(result)), ["needs_review"], want)
            self.assertIn(want, result["official"]["needs_review"][0]["reason"], want)
        # exactly RECENT_AUTO_DAYS before: still auto
        self.assertEqual(list(outcomes(plan(master(), official_records=[
            self.recent("OP-15", "夜明け", "2026-11-13")], now=NOW))), ["auto_register"])

    def test_recent_near_duplicate_of_another_official_record_is_review(self):
        recs = [self.recent("OP-15", "夜明け"), self.recent("OP-16", "夜明けの海")]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(outcomes(result), {"needs_review": ["夜明け【OP-15】", "夜明けの海【OP-16】"]})
        self.assertTrue(all("似た公式商品" in d["reason"] for d in result["official"]["needs_review"]))

    def test_recent_first_of_series_is_auto_once_approved(self):
        result = plan(master(), official_records=[self.recent("PEB-01", "夢の一枚")], now=NOW,
                      approved_codes=["PEB"])
        self.assertEqual(outcomes(result), {"auto_register": ["夢の一枚【PEB-01】"]})

    def test_recent_pokemon_box_needs_a_known_series_prefix(self):
        new = official("拡張パック「ニューダミー」", "ニューダミー", release_date="2026-12-03",
                       series_code="TS2")
        known = official("拡張パック「ムニキスゼロ」", "ムニキスゼロ", release_date="2026-10-01",
                         series_code="TS1")
        self.assertEqual(outcomes(plan(master(), official_records=[new, known], now=NOW)),
                         {"auto_register": ["ニューダミー"], "existing": ["ムニキスゼロ"]})
        result = plan(master(), official_records=[new], now=NOW)
        self.assertIn("新しい型番系列（TS）", result["official"]["needs_review"][0]["reason"])
        nocode = dict(new, series_code=None)
        result = plan(master(), official_records=[nocode, known], now=NOW)
        self.assertIn("型番がない", result["official"]["needs_review"][0]["reason"])

    def test_recent_autos_count_toward_the_per_run_cap(self):
        names = ["あかつき", "いなずま", "うずしお", "えんばん", "おおぞら", "かげろう"]
        recs = [self.recent(f"OP-{20 + n}", name) for n, name in enumerate(names)]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(len(result["official"]["needs_review"]), 6)
        self.assertTrue(all("上限" in d["reason"] for d in result["official"]["needs_review"]))
        result = plan(master(), official_records=recs[:5], now=NOW)
        self.assertEqual(len(result["official"]["auto_register"]), 5)

    def test_past_back_catalogue_is_never_registered_in_bulk(self):
        recs = [self.recent(f"OP-{20 + n}", f"むかし{n:02d}", "2025-0%d-01" % (1 + n % 9))
                for n in range(30)]
        result = plan(master(), official_records=recs, now=NOW, enabled=True)
        self.assertEqual(list(outcomes(result)), ["not_listed"])
        self.assertEqual(result["master_appends"], [])

    def test_first_of_a_new_series_needs_an_approval(self):
        peb = official("プレミアムエクストラブースター 夢の一枚【PEB-01】", "夢の一枚【PEB-01】",
                       "one_piece_box", "one_piece", series_code="PEB-01", release_date="2027-04-24",
                       official_url="https://www.onepiece-cardgame.com/products/peb01.html",
                       registration={"action": "review",
                                     "reason": "新しい型番系列（PEB）の最初の商品。BOX買取の対象か一度確認する"})
        self.assertEqual(outcomes(plan(master(), official_records=[peb], now=NOW)),
                         {"needs_review": ["夢の一枚【PEB-01】"]})
        for approval in (["PEB-01"], ["peb01"], ["PEB"]):
            result = plan(master(), official_records=[peb], enabled=True, now=NOW,
                          approved_codes=approval)
            self.assertEqual(outcomes(result), {"auto_register": ["夢の一枚【PEB-01】"]}, approval)
            r = dict(zip(MASTER_COLUMNS, result["master_appends"][0]["values"]))
            self.assertEqual((r["normalized_name"], r["display_name"]), ("peb-01", "夢の一枚【PEB-01】"))
        # Another code's approval does not count; an incomplete fetch is never approved.
        self.assertEqual(outcomes(plan(master(), official_records=[peb], now=NOW,
                                       approved_codes=["PRB-03"])), {"needs_review": ["夢の一枚【PEB-01】"]})
        partial = dict(peb, registration={"action": "review",
                                          "reason": "公式一覧の取得が不完全なため自動登録しない"})
        self.assertEqual(outcomes(plan(master(), official_records=[partial], now=NOW,
                                       approved_codes=["PEB"])), {"needs_review": ["夢の一枚【PEB-01】"]})

    def test_too_many_new_products_at_once_are_all_reviewed(self):
        recs = [self.op(f"OP-{n}", f"新{n}", "2027-03-01") for n in range(30, 36)]
        result = plan(master(), official_records=recs, now=NOW)
        self.assertEqual(result["master_appends"], [])
        self.assertEqual(len(result["official"]["needs_review"]), 6)
        self.assertIn("上限5件", result["official"]["needs_review"][0]["reason"])

    def test_approval_cell(self):
        from pokemon_box.master_registry import parse_approvals
        self.assertEqual(parse_approvals("PEB-01、ｐｒｂ03\nPEB  x?"), ["PEB", "PEB-01", "PRB-03"])
        self.assertEqual(parse_approvals(""), [])


class HelpersTest(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(series_code("【BOX】OP18 神の支配", "one_piece"), "OP-18")
        self.assertEqual(series_code("eb-2", "one_piece"), "EB-02")
        self.assertEqual(series_code("sv11b", "pokemon"), "SV11B")
        self.assertEqual(series_code("夢の一枚【PEB-01】", "one_piece"), "PEB-01")
        self.assertEqual(series_code("PEB01", "one_piece"), "PEB-01")
        self.assertEqual(series_code("【BOX】PEB-1 夢の一枚", "one_piece"), "PEB-01")
        self.assertEqual(series_code("新世界【XYZ-03】", "one_piece"), "XYZ-03")
        self.assertEqual(series_code("【BOX】新世界 PSA10", "one_piece"), "")
        self.assertEqual(normalize_url("https://www.pokemon-card.com/products/index.html?keyword=x"), "")
        self.assertEqual(normalize_url("http://www.a.com/b/"), normalize_url("https://a.com/b"))
        self.assertNotEqual(edition_words("X 限定版"), edition_words("X"))
        self.assertEqual(edition_words("X（再販）"), edition_words("X"))


if __name__ == "__main__":
    unittest.main()
