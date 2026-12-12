"""Read Pokemon BOX buyback prices from トレカラウンジ かんたん郵送買取.

The public list page (Next.js App Router, server rendered) embeds every
product card as React Server Component data in ``self.__next_f.push`` script
tags.  This module reads that embedded data; it calls no private API and
never signs in.  Published prices are stored unchanged.

Condition evidence (2026-12-10): the BOX list for grade 「未開封」 contains
both plain names (e.g. 「バイオレットex」) and separate products whose names
end in 「※シュリンクなし」 (e.g. 「バイオレットex ※シュリンクなし」), each
with its own price.  Only the explicit 「※シュリンクなし」 suffix is mapped
to the "シュリンクなし" condition.  No page states that a plain listing means
shrink-wrapped, so plain listings keep the site's raw grade label 「未開封」
and are never relabelled シュリンクあり.

Comparison rule (operator decision, 2026-12-11): a plain 「未開封」 listing of
a single BOX is compared in the first price group (有・未開封); see
``pokemon_box.models.SHOP_CONDITION_RULES``.  Special sets, cartons and packs
are classified and kept in the raw data but never compared.
"""

import json
import math
import re
import unicodedata
from datetime import datetime
from typing import Callable
from urllib.parse import urlencode

from collectors.common import (CARTON, OTHER, PACK, SPECIAL_SET, TARGET_BOX,
                               CollectionError, CollectionResult, PoliteFetcher,
                               RawListing, ScopeIntegrityError, is_over_limit, parse_price,
                               raw_from_record, run_cli, utc_now)
from pokemon_box.models import FetchStatus, PriceRecord, make_record
from pokemon_box.normalize import normalize_name
from pokemon_box.safety import validate_batch


SHOP_ID = "lounge"
BASE_URL = "https://kaitori.toreca-lounge.com"
LIST_PATH = "/products/pokemon/box"
GRADE = "未開封"
UNWRAPPED = "シュリンクなし"
LABELS = (GRADE, UNWRAPPED)
PAGE_SIZE = 100
MAX_PAGES = 20
HEADING = "【未開封BOX】"

_PUSH = re.compile(r"self\.__next_f\.push\((\[.*?\])\)</script>", re.S)
_TOTAL = re.compile(r'\["全",(\d+),"件"\]')
_PRODUCT = re.compile(r'"product":\{"productFormat"')
_PUBLIC_ID = re.compile(r"[A-Za-z0-9]{10,40}")
_UNWRAPPED_SUFFIX = re.compile(r"\s*※\s*シュリンク(?:なし|無し)\s*$")
# Listings that are not a single regular BOX.  Checked in this order.
_PACK_NAME = re.compile(r"未開封パック|[(（]\s*\d*\s*パック\s*[)）]")
_SET_NAME = re.compile(r"セット|デッキ|スペシャル\s*BOX|GOLDEN\s*BOX|FUTURISTIC\s*BOX|"
                       r"コレクターボックス|切手", re.I)
# 「ケース」 alone is a carton/case of BOXes; アタッシュケース(セット) is a
# sealed set product, not a carton (a substring match misread it before).
_CARTON_NAME = re.compile(r"カートン|(?<!アタッシュ)ケース(?!\s*セット)")


def classify(raw_name: str) -> str:
    value = unicodedata.normalize("NFKC", raw_name)
    if _PACK_NAME.search(value):
        return PACK
    if _SET_NAME.search(value):
        return SPECIAL_SET
    if _CARTON_NAME.search(value):
        return CARTON
    return TARGET_BOX


EXCLUDED_NOTES = {PACK: "パック（BOX単位ではない）", SPECIAL_SET: "スペシャルセット・デッキ等（BOX比較の対象外）",
                  CARTON: "カートン・ケース（BOX単位ではない）",
                  OTHER: "ポケモンカードのBOX以外"}


def list_url(page: int) -> str:
    return f"{BASE_URL}{LIST_PATH}?{urlencode({'grade': GRADE, 'page': page})}"


def _rsc_payload(html: str) -> str:
    parts = []
    for chunk in _PUSH.findall(html):
        try:
            item = json.loads(chunk)
        except json.JSONDecodeError as exc:
            raise CollectionError("unreadable embedded page data") from exc
        if isinstance(item, list) and len(item) == 2 and item[0] == 1 and isinstance(item[1], str):
            parts.append(item[1])
    if not parts:
        raise CollectionError("embedded page data not found")
    return "".join(parts)


def _rsc_string(value: object) -> str | None:
    """Return a literal RSC string; "$"-prefixed values are references."""
    if not isinstance(value, str):
        return None
    if value.startswith("$$"):
        return value[1:]
    if value.startswith("$"):
        return None
    return value


def parse_list_page(html: str) -> tuple[int, list[dict]]:
    """Return (published total count, product dicts) from one list page."""
    payload = _rsc_payload(html)
    if f'"children":"{HEADING}' not in payload:
        raise CollectionError("unexpected list heading (grade filter not applied?)")
    totals = {int(n) for n in _TOTAL.findall(payload)}
    if len(totals) != 1:
        raise CollectionError(f"total count not found or ambiguous: {sorted(totals)}")
    decoder = json.JSONDecoder()
    products = []
    for match in _PRODUCT.finditer(payload):
        try:
            product, _ = decoder.raw_decode(payload, match.start() + len('"product":'))
        except json.JSONDecodeError as exc:
            raise ScopeIntegrityError("unreadable product card data") from exc
        products.append(product)
    return totals.pop(), products


def split_name(raw_name: str) -> tuple[str, str]:
    """Return (product_name, raw_condition) using only explicit name markers."""
    value = unicodedata.normalize("NFKC", raw_name)
    stripped = _UNWRAPPED_SUFFIX.sub("", value).strip()
    if stripped != value.strip():
        if not stripped:
            raise ScopeIntegrityError(f"empty product name: {raw_name!r}")
        return normalize_name(stripped), UNWRAPPED
    return normalize_name(value), GRADE


def _raw_price(grades: object) -> object:
    if not isinstance(grades, list):
        return grades
    matching = [g.get("buyPrice") for g in grades if isinstance(g, dict) and g.get("grade") == GRADE]
    return matching[0] if len(matching) == 1 else (json.dumps(grades, ensure_ascii=False)
                                                   if grades else "")


def _price(grades: list) -> tuple[int | None, FetchStatus]:
    if not grades:
        return None, FetchStatus.UNAVAILABLE  # the site renders "-"
    matching = [g for g in grades if isinstance(g, dict) and g.get("grade") == GRADE]
    if len(matching) > 1:
        raise ScopeIntegrityError(f"multiple {GRADE} prices for one product")
    if not matching:
        return None, FetchStatus.ERROR
    raw = matching[0].get("buyPrice")
    if isinstance(raw, str) and "停止" in raw:
        return None, FetchStatus.SUSPENDED
    if raw is None or raw == "" or raw == 0 or (isinstance(raw, str) and raw.strip() in ("0", "-")):
        return None, FetchStatus.UNAVAILABLE
    price = parse_price(raw)
    if price is None:
        return None, (FetchStatus.OVER_LIMIT if is_over_limit(raw) else FetchStatus.ERROR)
    return price, FetchStatus.SUCCESS


class LoungeCollector:
    def __init__(self, fetcher: PoliteFetcher | None = None, *,
                 now: Callable[[], datetime] = utc_now) -> None:
        self.fetcher = fetcher or PoliteFetcher(accept="text/html")
        self.now = now
        self.excluded: dict[str, int] = {}
        self.raw: list[RawListing] = []

    def _exclude(self, reason: str) -> None:
        self.excluded[reason] = self.excluded.get(reason, 0) + 1

    def collect_with_report(self) -> CollectionResult:
        fetched_at = self.now()
        records: list[PriceRecord] = []
        self.excluded = {}
        self.raw = []
        failures: dict[str, str] = {}
        seen_ids: set[str] = set()
        seen_keys: set[tuple[str, str]] = set()
        listed = 0
        try:
            expected_total = expected_pages = None
            for page in range(1, MAX_PAGES + 1):
                url = list_url(page)
                total, products = parse_list_page(self.fetcher.get_text(url))
                if page == 1:
                    expected_total = total
                    expected_pages = math.ceil(total / PAGE_SIZE)
                    if total == 0 or expected_pages > MAX_PAGES:
                        raise CollectionError(f"empty or oversized list: {total} items")
                elif total != expected_total:
                    raise CollectionError(f"total count changed during collection: {url}")
                expected_on_page = (PAGE_SIZE if page < expected_pages else
                                    expected_total - PAGE_SIZE * (expected_pages - 1))
                if len(products) != expected_on_page:
                    raise CollectionError(
                        f"page {page} has {len(products)} products, expected {expected_on_page}")
                for product in products:
                    records_item = self._record(product, fetched_at, seen_ids, seen_keys)
                    listed += 1
                    if records_item is not None:
                        records.append(records_item)
                if page == expected_pages:
                    break
            if listed != expected_total:
                raise CollectionError(f"incomplete list: expected {expected_total}, got {listed}")
        except ScopeIntegrityError as exc:
            records.clear()
            failures = {label: str(exc) for label in LABELS}
        except CollectionError as exc:
            failures = {label: str(exc) for label in LABELS}
        counts = {label: sum(r.raw_condition == label for r in records) for label in LABELS}
        if records:
            validate_batch(records)
        return CollectionResult(records, counts, fetched_at, failures, list(self.raw))

    def _record(self, product: object, fetched_at: datetime,
                seen_ids: set[str], seen_keys: set[tuple[str, str]]) -> PriceRecord | None:
        if not isinstance(product, dict):
            raise ScopeIntegrityError("invalid product card")
        public_id = _rsc_string(product.get("publicId"))
        raw_name = _rsc_string(product.get("productName"))
        grades = product.get("grades")
        if (public_id is None or not _PUBLIC_ID.fullmatch(public_id) or
                not raw_name or not raw_name.strip() or not isinstance(grades, list)):
            raise ScopeIntegrityError(f"unexpected product identity: {product.get('publicId')!r}")
        if public_id in seen_ids:
            raise ScopeIntegrityError(f"duplicate product id {public_id}")
        seen_ids.add(public_id)
        source_url = f"{BASE_URL}/product/{public_id}"
        raw_price = _raw_price(grades)
        category = (classify(raw_name) if product.get("brand") == "POKEMON"
                    and product.get("productFormat") == "BOX" else OTHER)
        if category != TARGET_BOX:
            self._exclude(category)
            self.raw.append(RawListing(SHOP_ID, raw_name, raw_price, GRADE, source_url,
                                       fetched_at, category, note=EXCLUDED_NOTES[category],
                                       store_item_id=public_id))
            return None
        product_name, raw_condition = split_name(raw_name)
        key = (product_name, raw_condition)
        if key in seen_keys:
            raise ScopeIntegrityError(f"duplicate product {product_name!r} ({raw_condition})")
        seen_keys.add(key)
        price, status = _price(grades)
        record = make_record(
            shop_id=SHOP_ID, raw_name=raw_name, product_name=product_name,
            game_type="pokemon", product_type="box", raw_condition=raw_condition,
            price=price, fetched_at=fetched_at, source_url=source_url, status=status)
        self.raw.append(raw_from_record(record, raw_price, store_item_id=public_id))
        return record

    def collect(self) -> list[PriceRecord]:
        result = self.collect_with_report()
        if result.failures:
            raise CollectionError("; ".join(sorted(set(result.failures.values()))))
        return result.records


def main() -> int:
    return run_cli(LoungeCollector, "Read トレカラウンジ's published Pokemon BOX mail-in prices")


if __name__ == "__main__":
    raise SystemExit(main())
