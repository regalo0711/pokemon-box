"""Read the public price list of 買取北斎 (kaitori-hokusai.com) as raw data only.

The top page server-renders a static HTML price list (``#public-pricelist``):
one ``h4.pricelist-category-title`` per section, then cells holding
``span.name-main`` (product name), ``span.name-suffix`` (series code such as
``[M7]``) and ``span.item-price-display`` (price text).  This module reads
that HTML only; it calls no API and never signs in.

Price groups (operator's rule, approved 2026-12-12; the store itself does
not say what its prices mean, see docs/hokusai_price_groups_2026-12-12.md):
a row with two prices such as 「6,800円 / 6,100円」 gives the left price to
シュリンクあり (第1価格) and the right price to シュリンクなし (第2価格); a
row with one price gives シュリンクあり only.  Each record's raw condition is
the position label (「2価格掲載の左」 etc.), never an invented state, and
the rule lives in ``SHOP_CONDITION_RULES`` so no other store is affected.
The published price text is kept unchanged in the raw data.
"""

import json
import re
import sys
import unicodedata
from collections import Counter
from datetime import datetime
from html.parser import HTMLParser
from typing import Callable

from collectors.common import (CARTON, OTHER, PACK, SPECIAL_SET, TARGET_BOX,
                               CollectionError, CollectionResult, PoliteFetcher,
                               RawListing, ScopeIntegrityError, is_over_limit, parse_price,
                               raw_from_record, utc_now)
from pokemon_box.models import (HOKUSAI_LEFT, HOKUSAI_NO_PRICE_FIRST, HOKUSAI_NO_PRICE_SECOND,
                                HOKUSAI_RIGHT, HOKUSAI_SINGLE, FetchStatus, PriceGroup,
                                PriceRecord,
                                make_record)
from pokemon_box.safety import validate_batch


SHOP_ID = "hokusai"
LIST_URL = "https://kaitori-hokusai.com/"
POKEMON_SECTION = "ポケモンカード"
OTHER_SECTION = "その他"
# Store-wide note under the list; used as the raw condition label when present.
CONDITION_NOTE = "上記は美品の買取価格です"
RAW_CONDITION = "美品"
SCOPES = ("シュリンクあり", "シュリンクなし")   # 設定・ログ count headings
_SUSPENDED = re.compile(r"停止|中止|終了|受付不可")
_UNAVAILABLE = re.compile(r"^\s*(?:[-－―ー]+|0円|価格未定|未定|お問い?合わ?せ|要相談)?\s*$")

_PRICE_TEXT = re.compile(r"^\s*(\d[\d,]*円)\s*(?:/\s*(\d[\d,]*円)\s*)?$")
_UPDATED = re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})\s*更新")
_NON_POKEMON = re.compile(r"ワンピース|ルフィ|遊戯王|ONE\s*PIECE", re.I)
_PACK_NAME = re.compile(r"パック")
_SET_NAME = re.compile(r"セット|デッキ|アタッシュケース")
# 「ケース」 alone is a carton/case of BOXes; アタッシュケース(セット) is a
# sealed set product, not a carton (a substring match misread it before).
_CARTON_NAME = re.compile(r"カートン|(?<!アタッシュ)ケース(?!\s*セット)")

RULE = "ユーザー承認ルール（左・1価格=シュリンクあり、右=シュリンクなし。店舗の明示ではない）"
EXCLUDED_NOTES = {SPECIAL_SET: "スペシャルセット・デッキ等（BOX比較の対象外）",
                  CARTON: "カートン・ケース（BOX単位ではない）",
                  PACK: "パック・プロモ（BOX単位ではない）",
                  OTHER: "「その他」欄の商品（BOX比較の対象外）"}


def classify_other(raw_name: str) -> str:
    """Category for a row of the 「その他」 section (never TARGET_BOX)."""
    value = unicodedata.normalize("NFKC", raw_name)
    if _NON_POKEMON.search(value):
        return OTHER
    if _CARTON_NAME.search(value):
        return CARTON
    if _SET_NAME.search(value):
        return SPECIAL_SET
    if _PACK_NAME.search(value):
        return PACK
    return OTHER


def split_prices(text: str) -> list[str] | None:
    """Return the published price pieces (["6,800円", "6,100円"]) or None."""
    match = _PRICE_TEXT.match(unicodedata.normalize("NFKC", text))
    if not match:
        return None
    return [piece for piece in match.groups() if piece]


def price_records(name: str, product_name: str, price_text: str,
                  fetched_at: datetime) -> list[tuple[PriceRecord, str]]:
    """Records for one Pokemon BOX row, each with the note for its raw row.

    Two prices -> 第1 (left) and 第2 (right); one price -> 第1 only, so the
    第2 column is reported as not listed.  A price text that cannot be read
    gives an error record in both columns (the last good prices are kept); a
    suspension or an explicit "no price" gives that status in both columns.
    """
    def record(label, price, status):
        return make_record(shop_id=SHOP_ID, raw_name=name, product_name=product_name,
                           game_type="pokemon", product_type="box", raw_condition=label,
                           price=price, fetched_at=fetched_at, source_url=LIST_URL,
                           status=status)

    pieces = split_prices(price_text)
    if pieces is None:
        status = (FetchStatus.SUSPENDED if _SUSPENDED.search(price_text)
                  else FetchStatus.UNAVAILABLE if _UNAVAILABLE.match(price_text)
                  else FetchStatus.ERROR)
        note = {FetchStatus.SUSPENDED: "買取停止の表示（有効価格として扱わない）",
                FetchStatus.UNAVAILABLE: "価格の表示なし（有効価格として扱わない）",
                FetchStatus.ERROR: "価格の形式を読み取れない（前回の価格を保持）"}[status]
        return [(record(HOKUSAI_NO_PRICE_FIRST, None, status), note),
                (record(HOKUSAI_NO_PRICE_SECOND, None, status), note)]
    labels = (HOKUSAI_LEFT, HOKUSAI_RIGHT) if len(pieces) == 2 else (HOKUSAI_SINGLE,)
    out = []
    for label, piece in zip(labels, pieces):
        price = parse_price(piece)
        status = (FetchStatus.SUCCESS if price
                  else FetchStatus.OVER_LIMIT if is_over_limit(piece) else FetchStatus.ERROR)
        where = {HOKUSAI_LEFT: "左", HOKUSAI_RIGHT: "右", HOKUSAI_SINGLE: "唯一"}[label]
        out.append((record(label, price if status == FetchStatus.SUCCESS else None, status),
                    f"掲載価格「{price_text}」の{where}の価格「{piece}」。{RULE}"))
    return out


class _PriceListParser(HTMLParser):
    """Collect sections, cells, update date and notes inside #public-pricelist."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found = 0
        self.depth = 0            # element depth inside the section (0 = outside)
        self.section: str | None = None
        self.sections: list[str] = []
        self.cells: list[dict] = []
        self.cell: dict | None = None
        self.capture: str | None = None   # which text we are reading now
        self.buffer: list[str] = []
        self.updated: list[str] = []
        self.notes: list[str] = []
        self.loose_text: list[str] = []   # section text outside cells/headings

    _VOID = {"img", "br", "hr", "input", "meta", "link", "source", "wbr"}

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if not self.depth:
            if attr.get("id") == "public-pricelist":
                self.found += 1
                self.depth = 1
            return
        if tag not in self._VOID:
            self.depth += 1
        if tag == "h4" and "pricelist-category-title" in classes:
            self._begin("section")
        elif tag == "td" and "item-cell" in classes:
            self.cell = {"section": self.section, "name": None, "suffix": None, "price": None}
        elif tag == "span" and self.cell is not None and self.capture is None:
            for cls, key in (("name-main", "name"), ("name-suffix", "suffix"),
                             ("item-price-display", "price")):
                if cls in classes:
                    if self.cell[key] is not None:
                        raise ScopeIntegrityError(f"cell has two {cls} values")
                    self._begin(key)
        elif tag == "span" and "date-display" in classes:
            self._begin("date")
        elif tag == "p" and self.cell is None:
            self._begin("note")

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if self.capture is not None and tag in ("h4", "span", "p"):
            self._finish()
        if tag == "td" and self.cell is not None:
            self.cells.append(self.cell)
            self.cell = None
        self.depth -= 1

    def handle_data(self, data):
        if not self.depth:
            return
        if self.capture is not None:
            self.buffer.append(data)
        elif data.strip():
            self.loose_text.append(data.strip())

    def _begin(self, what: str) -> None:
        self.capture, self.buffer = what, []

    def _finish(self) -> None:
        text = " ".join("".join(self.buffer).split())
        what, self.capture, self.buffer = self.capture, None, []
        if what == "section":
            self.section = text
            self.sections.append(text)
        elif what == "date":
            self.updated.append(text)
        elif what == "note":
            if text:
                self.notes.append(text)
        else:
            self.cell[what] = text


def parse_price_list(html: str) -> dict:
    """Return {"updated": "2026-12-11", "sections": [...], "cells": [...], "notes": [...]}."""
    parser = _PriceListParser()
    parser.feed(html)
    parser.close()
    if parser.found != 1:
        raise CollectionError(f"price list section found {parser.found} times")
    dates = {m.groups() for text in parser.updated for m in [_UPDATED.search(text)] if m}
    if len(dates) != 1:
        raise CollectionError(f"update date not found or ambiguous: {parser.updated}")
    y, m, d = dates.pop()
    if POKEMON_SECTION not in parser.sections:
        raise CollectionError(f"section {POKEMON_SECTION!r} not found: {parser.sections}")
    if parser.sections.count(POKEMON_SECTION) != 1:
        raise ScopeIntegrityError(f"section {POKEMON_SECTION!r} appears more than once")
    cells = []
    for cell in parser.cells:
        if cell["name"] is None and cell["suffix"] is None and cell["price"] is None:
            continue  # empty filler cell when a section has an odd number of rows
        if not cell["name"] or cell["price"] is None:
            raise ScopeIntegrityError(f"price list cell without name or price: {cell}")
        cells.append(cell)
    return {"updated": f"{int(y):04d}-{int(m):02d}-{int(d):02d}", "sections": parser.sections,
            "cells": cells, "notes": parser.notes, "loose_text": parser.loose_text}


def raw_name(cell: dict) -> str:
    return f"{cell['name']} {cell['suffix']}" if cell["suffix"] else cell["name"]


class HokusaiCollector:
    """Pokemon BOX prices by the operator's position rule (module docstring)."""

    def __init__(self, fetcher: PoliteFetcher | None = None, *,
                 now: Callable[[], datetime] = utc_now) -> None:
        self.fetcher = fetcher or PoliteFetcher(accept="text/html")
        self.now = now
        self.updated: str | None = None
        self.notes: list[str] = []
        self.skipped_sections: dict[str, int] = {}
        self.excluded: dict[str, int] = {}

    def collect_with_report(self) -> CollectionResult:
        fetched_at = self.now()
        self.updated, self.notes = None, []
        self.skipped_sections, self.excluded = {}, {}
        raw: list[RawListing] = []
        records: list[PriceRecord] = []
        failures: dict[str, str] = {}
        try:
            page = parse_price_list(self.fetcher.get_text(LIST_URL))
            self.updated, self.notes = page["updated"], page["notes"]
            condition = RAW_CONDITION if any(CONDITION_NOTE in n for n in self.notes) else ""
            seen: set[str] = set()
            for cell in page["cells"]:
                section = cell["section"]
                name = raw_name(cell)
                if section == POKEMON_SECTION:
                    if name in seen:
                        raise ScopeIntegrityError(f"duplicate listing {name!r}")
                    seen.add(name)
                    for record, note in price_records(name, cell["name"], cell["price"],
                                                      fetched_at):
                        records.append(record)
                        listing = raw_from_record(record, cell["price"], note)
                        # Keep the store-wide 「美品」 note visible in the raw data.
                        raw.append(RawListing(**{**listing.__dict__, "note": (
                            f"{listing.note}。店舗注記: {condition}" if condition
                            else listing.note)}))
                elif section == OTHER_SECTION:
                    category = classify_other(cell["name"])
                    self.excluded[category] = self.excluded.get(category, 0) + 1
                    raw.append(RawListing(SHOP_ID, name, cell["price"], condition, LIST_URL,
                                          fetched_at, category, note=EXCLUDED_NOTES[category]))
                else:
                    # ワンピースカード / シングルカード etc.: not Pokemon BOX, not exported.
                    key = section or "(見出しなし)"
                    self.skipped_sections[key] = self.skipped_sections.get(key, 0) + 1
            if not seen:
                raise CollectionError(f"section {POKEMON_SECTION!r} has no listings")
            if records:
                validate_batch(records)
        except CollectionError as exc:
            raw, records = [], []
            failures = {scope: str(exc) for scope in SCOPES}
        # Rows listed per column (any status), as for the other stores.
        counts = {scope: sum(1 for r in records if r.price_group == group)
                  for scope, group in zip(SCOPES, (PriceGroup.FIRST, PriceGroup.SECOND))}
        # Date only, as the store prints it (no time is shown or invented).
        updated = self.updated or ""
        return CollectionResult(records, counts, fetched_at, failures, raw, updated,
                                f"{updated.replace('-', '/')} 更新" if updated else "")

    def collect(self) -> list:
        result = self.collect_with_report()
        if result.failures:
            raise CollectionError("; ".join(sorted(set(result.failures.values()))))
        return result.records


def summarize(raw: list[RawListing]) -> dict:
    """Listings (not price rows) by category and, for target BOX, by number of prices."""
    listings = {(item.category, item.raw_name): item for item in raw}
    by_prices = Counter()
    for (category, _), item in listings.items():
        if category == TARGET_BOX:
            prices = split_prices(str(item.raw_price))
            by_prices["読取不可" if prices is None else f"{len(prices)}価格"] += 1
    return {"category": dict(Counter(category for category, _ in listings)),
            "target_box_by_price_count": dict(by_prices)}


def main() -> int:
    """Read-only: print every raw listing as JSON (no Sheets, no records)."""
    collector = HokusaiCollector()
    result = collector.collect_with_report()
    if result.failures:
        print(f"collection failed: {result.failures}", file=sys.stderr)
        return 1
    rows = [{"raw_name": r.raw_name, "raw_price": r.raw_price, "raw_condition": r.raw_condition,
             "category": r.category, "note": r.note, "source_url": r.source_url,
             "fetched_at": r.fetched_at.isoformat()} for r in result.raw]
    json.dump(rows, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    print(f"updated {collector.updated}; {summarize(result.raw)}; "
          f"skipped sections: {collector.skipped_sections}; records: {len(result.records)}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
