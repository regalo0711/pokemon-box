"""メゾン『店頭買取価格表』を比較に含める切替（SNS_MAISON_STOREFRONT_AS_NORMAL、既定 OFF）の試験。"""
import os
import unittest
from unittest import mock

from pokemon_box.models import Condition
from pokemon_box.sns_ocr import export as sx
from pokemon_box.sns_ocr.models import PriceKind
from pokemon_box.sns_ocr.stores import maison
from test_sns_export import NOW, obs

ENV = maison.STOREFRONT_SWITCH_ENV


def env(value):
    """切替の環境変数を value に（None なら未設定に）した状態。"""
    if value is None:
        clean = {k: v for k, v in os.environ.items() if k != ENV}
        return mock.patch.dict(os.environ, clean, clear=True)
    return mock.patch.dict(os.environ, {ENV: value})


class SwitchValueTests(unittest.TestCase):
    def test_default_is_off(self):
        self.assertFalse(maison.storefront_as_normal({}))
        for v in ("", "0", "false", "no", "off", "x"):
            self.assertFalse(maison.storefront_as_normal({ENV: v}), v)
        for v in ("1", "true", "TRUE", " yes ", "on"):
            self.assertTrue(maison.storefront_as_normal({ENV: v}), v)


class ClassifyTitleTests(unittest.TestCase):
    OTHERS = [("ピックアップ買取", ("pickup", PriceKind.PICKUP, "")),
              ("BOX買取価格表", ("normal", PriceKind.NORMAL, "")),
              ("???", ("", PriceKind.NORMAL, ""))]

    def test_off_keeps_current_behaviour(self):
        for title in ("店頭買取価格表", "店頭限定買取価格表", "店頭のみ買取価格表", "店頭限定"):
            self.assertEqual(maison.classify_title(title, as_normal=False),
                             ("store_only", PriceKind.STORE_ONLY, "店頭限定"), title)
        for title, want in self.OTHERS:
            self.assertEqual(maison.classify_title(title, as_normal=False), want, title)

    def test_off_by_default_from_environment(self):
        with env(None):
            self.assertEqual(maison.classify_title("店頭買取価格表")[1], PriceKind.STORE_ONLY)

    def test_on_only_storefront_table_becomes_normal(self):
        self.assertEqual(maison.classify_title("店頭買取価格表", as_normal=True),
                         ("storefront", PriceKind.NORMAL, "店頭買取価格表"))
        with env("1"):
            self.assertEqual(maison.classify_title("店頭買取価格表")[1], PriceKind.NORMAL)
        for title in ("店頭限定買取価格表", "店頭のみ買取価格表", "店頭限定", "店頭買取"):
            self.assertEqual(maison.classify_title(title, as_normal=True)[1], PriceKind.STORE_ONLY, title)
        for title, want in self.OTHERS:
            self.assertEqual(maison.classify_title(title, as_normal=True), want, title)


def cases():
    """メゾン店頭表の行（ON で読んだ形）・従来の店頭限定・他店舗の店頭限定・カートン・停止。"""
    return {
        "maison_storefront": obs("maison", "ブラックボルト", Condition.SEALED, 20000,
                                 note=maison.STOREFRONT_TITLE),
        "maison_store_only": obs("maison", "ホワイトフレア", Condition.SEALED, 19000,
                                 pkind=PriceKind.STORE_ONLY, note="店頭限定"),
        "bancho_store_only": obs("bancho", "ブラックボルト", Condition.SEALED, 18000,
                                 pkind=PriceKind.STORE_ONLY, note="店頭限定"),
        "carton": obs("bancho", "ブラックボルト", Condition.UNOPENED, 90000, game="one_piece",
                      kind="carton", pkind=PriceKind.CARTON),
    }


class ExportSwitchTests(unittest.TestCase):
    def run_export(self, value):
        c = cases()
        with env(value):
            current, history, skipped = sx.to_price_records(list(c.values()), now=NOW)
        reasons = {id(o): r for o, r in skipped}
        return c, current, history, reasons

    def test_off_storefront_rows_stay_out_of_comparison(self):
        for value in (None, "0"):
            c, current, history, reasons = self.run_export(value)
            self.assertEqual(current, [], value)
            self.assertEqual(len(history), 4)      # 履歴には全て残る
            for key in c:
                want = sx.CARTON_KIND if key == "carton" else sx.STORE_ONLY
                self.assertEqual(reasons[id(c[key])], want, key)
            rec = next(r for r in history if r.price == 20000)
            self.assertIsNone(rec.price_group)
            self.assertTrue(rec.raw_condition.startswith("店頭限定"))

    def test_on_only_maison_storefront_rows_are_compared(self):
        c, current, history, reasons = self.run_export("1")
        self.assertEqual([(r.shop_id, r.price, r.raw_condition) for r in current],
                         [("maison", 20000, "シュリンクあり")])
        self.assertIsNotNone(current[0].price_group)
        self.assertNotIn(id(c["maison_storefront"]), reasons)
        self.assertEqual(reasons[id(c["maison_store_only"])], sx.STORE_ONLY)
        self.assertEqual(reasons[id(c["bancho_store_only"])], sx.STORE_ONLY)
        self.assertEqual(reasons[id(c["carton"])], sx.CARTON_KIND)
        self.assertEqual(c["maison_storefront"].conditions_note, "店頭買取価格表")

    def test_on_stopped_storefront_row_is_not_compared(self):
        from pokemon_box.sns_ocr.models import Availability
        o = obs("maison", "ブラックボルト", Condition.SEALED, None, note=maison.STOREFRONT_TITLE,
                availability=Availability.STOPPED)
        with env("1"):
            current, _, skipped = sx.to_price_records([o], now=NOW)
        self.assertEqual((current, skipped[0][1]), ([], sx.NO_PRICE))

    def test_storefront_note_from_other_shop_is_not_affected(self):
        o = obs("bancho", "ブラックボルト", Condition.SEALED, 20000, note=maison.STOREFRONT_TITLE)
        for value in (None, "1"):
            with env(value):
                current, _, _ = sx.to_price_records([o], now=NOW)
            self.assertEqual(len(current), 1, value)   # 他店舗の通常価格は従来どおり


if __name__ == "__main__":
    unittest.main()
