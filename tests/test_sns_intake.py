"""Semi-automatic intake of SNS price posts (text pasted by a person)."""
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pokemon_box.models import PriceGroup, PriceRecord
from pokemon_box.sheet_schema import MASTER_HEADERS
from pokemon_box.sns_intake import (AMBIGUOUS, CONFIRMED, EXPIRED, MATCHED, PENDING, SEALED,
                                    STORE, SUPERSEDED, UNMATCHED, UNSEALED, auto_confirm,
                                    match_listings, parse_post_text, read_review_csv,
                                    resolve_current, to_price_records, why_not_compared,
                                    write_review_csv)
from test_multi_shop import master_row

JST = timezone(timedelta(hours=9))
POSTED = datetime(2026, 12, 11, 12, 51, tzinfo=JST)
NOW = datetime(2026, 12, 11, 18, 0, tzinfo=JST)
FIXTURES = Path(__file__).parent / "fixtures" / "sns"
MASTER = [MASTER_HEADERS[:]] + [master_row(*m) for m in (
    ("ハドウシーカー", "ハドウシーカー"), ("MEGAドリームex", "メガドリームex"),
    ("ブラックボルト", "ブラックボルト"), ("ホワイトフレア", "ホワイトフレア"),
    ("ロケット団の栄光", "ロケット団の栄光"), ("熱風のアリーナ", "熱風のアリーナ"),
    ("ポケモンカード151", "ポケモンカード151"))]


def parse(name, shop, *, posted=POSTED, url="https://x.com/s/status/1", source="本文"):
    text = (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    return parse_post_text(text, shop_id=shop, post_url=url, posted_at=posted,
                           fetched_at=NOW, source=source)


class MaisonListTests(unittest.TestCase):
    def setUp(self):
        self.items = parse("maison_box_list", "maison")

    def test_all_31_lines_with_published_price_text_unchanged(self):
        self.assertEqual(len(self.items), 31)
        by_name = {i.raw_name: i for i in self.items}
        self.assertEqual(by_name["レイジングサーフ"].raw_price, "¥12,500円")
        self.assertEqual(by_name["レイジングサーフ"].price, 12500)
        self.assertEqual(by_name["ハドウシーカー"].raw_price, "6,800円")
        self.assertEqual(by_name["30th CELEBRATION"].price, 18700)
        # "151" and "9種" are names, never prices.
        self.assertEqual(by_name["151"].price, 38000)
        self.assertEqual(by_name["9種セット（ダンボール）"].price, 13700)

    def test_heading_is_kept_but_never_mapped_to_a_price_group(self):
        item = self.items[0]
        self.assertEqual(item.raw_condition, "BOX/未開封商品 買取表")
        self.assertEqual(item.condition_basis, "見出し「BOX/未開封商品 買取表」")
        self.assertEqual(item.explicit_condition, "")
        self.assertTrue(item.limited)  # 「上限に達した場合は…終了」
        listings = auto_confirm(resolve_current(match_listings(self.items, MASTER), NOW))
        self.assertEqual(to_price_records(listings), [])
        hadou = next(i for i in listings if i.raw_name == "ハドウシーカー")
        self.assertEqual(hadou.review, PENDING)
        self.assertIn("推測で分類しない", why_not_compared(hadou))

    def test_matching_against_master(self):
        listings = {i.raw_name: i for i in match_listings(self.items, MASTER)}
        self.assertEqual(listings["MEGAドリームex"].match, MATCHED)
        self.assertEqual(listings["MEGAドリームex"].product_name, "メガドリームex")
        self.assertEqual(listings["9種セット（ダンボール）"].match, UNMATCHED)
        self.assertEqual(listings["151"].match, UNMATCHED)  # alias not added yet


class CorrectionAndLatestTests(unittest.TestCase):
    def test_price_change_post_has_explicit_condition_and_becomes_a_record(self):
        later = POSTED + timedelta(hours=4, minutes=31)
        listings = parse("maison_box_list", "maison") + parse(
            "maison_correction", "maison", posted=later, url="https://x.com/s/status/2")
        listings = auto_confirm(resolve_current(match_listings(listings, MASTER), NOW))
        change = listings[-1]
        self.assertEqual((change.raw_name, change.raw_price, change.explicit_condition),
                         ("ハドウシーカー", "6500円", SEALED))
        self.assertIn("変更", change.note)
        records = to_price_records(listings)
        self.assertEqual(len(records), 1)
        self.assertIsInstance(records[0], PriceRecord)
        self.assertEqual((records[0].price, records[0].price_group, records[0].source_url),
                         (6500, PriceGroup.FIRST, "https://x.com/s/status/2"))

    def test_newer_full_list_supersedes_and_old_posts_expire(self):
        old = parse("bancho_text", "bancho", posted=POSTED - timedelta(hours=30),
                    url="https://x.com/b/status/0")
        yesterday = parse("bancho_text", "bancho", posted=POSTED - timedelta(hours=3),
                          url="https://x.com/b/status/1")
        today = parse("bancho_text", "bancho", url="https://x.com/b/status/2")
        listings = resolve_current(old + yesterday + today, NOW)
        self.assertTrue(all(i.review == EXPIRED for i in listings[:5]))
        self.assertTrue(all(i.review == SUPERSEDED for i in listings[5:10]))
        self.assertTrue(all(i.review == PENDING for i in listings[10:]))


class BanchoTests(unittest.TestCase):
    def setUp(self):
        self.items = match_listings(parse("bancho_text", "bancho"), MASTER)

    def test_heading_and_inline_conditions_stop_and_channel(self):
        got = [(i.raw_name, i.explicit_condition, i.condition_basis, i.stopped)
               for i in self.items]
        self.assertEqual(got, [
            ("ブラックボルト", SEALED, "見出し「シュリンクあり」", False),
            ("ホワイトフレア", SEALED, "見出し「シュリンクあり」", False),
            ("ブラックボルト", UNSEALED, "見出し「シュリンクなし」", False),
            ("ロケット団の栄光", UNSEALED, "行内の記載", False),
            ("熱風のアリーナ", UNSEALED, "見出し「シュリンクなし」", True)])
        self.assertTrue(all(i.limited and i.channel == STORE for i in self.items))

    def test_records_only_for_confirmed_not_stopped_listings(self):
        listings = auto_confirm(resolve_current(self.items, NOW))
        records = to_price_records(listings)
        self.assertEqual([(r.product_name, r.price_group, r.price) for r in records], [
            ("ブラックボルト", PriceGroup.FIRST, 19200), ("ホワイトフレア", PriceGroup.FIRST, 18100),
            ("ブラックボルト", PriceGroup.SECOND, 17000),
            ("ロケット団の栄光", PriceGroup.SECOND, 15500)])
        self.assertEqual(why_not_compared(listings[-1]), "買取停止・募集終了")

    def test_ocr_drafts_are_never_confirmed_automatically(self):
        drafts = match_listings(parse("bancho_text", "bancho", source="画像OCR"), MASTER)
        listings = auto_confirm(resolve_current(drafts, NOW))
        self.assertTrue(all(i.review == PENDING for i in listings))
        self.assertEqual(to_price_records(listings), [])


class ReviewCsvTests(unittest.TestCase):
    def test_round_trip_after_a_person_confirms_a_row(self):
        items = match_listings(parse("bancho_text", "bancho", source="画像OCR"), MASTER)
        with tempfile.TemporaryDirectory() as tmp:
            path = write_review_csv(Path(tmp) / "review.csv", items)
            text = path.read_text(encoding="utf-8-sig")
            self.assertIn("確認状態", text.splitlines()[0])
            self.assertIn("買取停止・募集終了", text.splitlines()[0])
            path.write_text(text.replace(f",{PENDING},画像OCR", f",{CONFIRMED},画像OCR", 1),
                            encoding="utf-8-sig")
            back = read_review_csv(path)
        self.assertEqual(back[0], replace(items[0], review=CONFIRMED))
        self.assertEqual(back[1:], items[1:])
        self.assertEqual(len(to_price_records(back)), 1)

    def test_unknown_review_state_is_rejected(self):
        items = parse("bancho_text", "bancho")
        with tempfile.TemporaryDirectory() as tmp:
            path = write_review_csv(Path(tmp) / "review.csv", items)
            text = path.read_text(encoding="utf-8-sig").replace(PENDING, "たぶんOK", 1)
            path.write_text(text, encoding="utf-8-sig")
            with self.assertRaises(ValueError):
                read_review_csv(path)

    def test_two_master_rows_for_one_key_stay_ambiguous(self):
        master = MASTER + [master_row("ハドウシーカー BOX", "ハドウシーカー box版")]
        master[-1][3] = "【BOX】ハドウシーカー"
        items = [replace(parse("bancho_text", "bancho")[0], raw_name="ハドウシーカー [M7]")]
        self.assertEqual(match_listings(items, master)[0].match, AMBIGUOUS)


if __name__ == "__main__":
    unittest.main()
