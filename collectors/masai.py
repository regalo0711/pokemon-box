"""Read Pokemon BOX buyback prices from トレカマサイ's public price list.

Source: https://www.masai-tcg.com/products?category=pokemon-card (robots.txt
allows /products and disallows /api, so only the public HTML page is read).
The page is server-rendered by Next.js.  Every product card is read twice and
the two copies must agree:

* the rendered HTML card (name, headline price, ``<select>`` of conditions);
* the embedded React Server Components payload (``self.__next_f.push``),
  whose ``variants`` list labels every condition, including products with a
  single condition where the HTML shows no label.

Only the store's explicit labels "シュリンク付き" / "シュリンク無し" are kept.
"ペリペリ無し" / "統一パック" and anything unknown are not BOX shrink states
and are skipped.  This module stores published prices unchanged.
"""

import json
import re
import unicodedata
from datetime import datetime
from html.parser import HTMLParser
from typing import Callable

from collectors.common import (CARTON, OTHER, PACK, SPECIAL_SET, TARGET_BOX,
                               CollectionError, CollectionResult, PoliteFetcher,
                               RawListing, ScopeIntegrityError, is_over_limit, parse_price,
                               raw_from_record, run_cli, utc_now)
from pokemon_box.models import FetchStatus, PriceRecord, make_record
from pokemon_box.normalize import normalize_name
from pokemon_box.safety import validate_batch

LIST_URL = "https://www.masai-tcg.com/products?category=pokemon-card"
CATEGORY_LABEL = "ポケモンカード"
# Store label -> project raw condition label (also the counts/failures key).
CONDITION_LABELS = {"シュリンク付き": "シュリンクあり", "シュリンク無し": "シュリンクなし"}
SCOPES = tuple(CONDITION_LABELS.values())
MAX_CARDS = 500
SUSPENDED_TERMS = ("買取停止", "買取休止")
# A BOX card is exactly 『name』(CODE).  Anything else (…セット, cartons, packs)
# is not a single BOX and is excluded.
BOX_NAME = re.compile(r"^『(?P<name>[^『』]+)』\((?P<code>[A-Za-z0-9-]{2,12})\)$")
EXCLUDED_TERMS = ("カートン", "ケース", "パック", "セット", "デッキ", "スリーブ",
                  "サプライ", "シングル", "1pack", "pack")
_REF = re.compile(r"\$L?([0-9a-f]+)")


# The price list shows e.g. 「2026/12/12 14:45 現在」.  The store does not say
# whether this is when a price changed or when the list was generated, so it
# is recorded as the store's own display, at minute precision, in JST (the
# store's local time; it matched Japan time when observed).
_UPDATED = re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})(?:<!-- -->)?\s*現在")


def store_updated(html: str) -> tuple[str, str]:
    """(value, displayed text) of the 「… 現在」 time, or ("", "") if absent or
    ambiguous.  A missing display never fails the collection."""
    found = {m.groups() for m in _UPDATED.finditer(html)}
    if len(found) != 1:
        return "", ""
    y, mo, d, h, mi = (int(x) for x in found.pop())
    return (f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}+09:00",
            f"{y:04d}/{mo:02d}/{d:02d} {h:02d}:{mi:02d} 現在")


class _CardParser(HTMLParser):
    """Collect product cards from the rendered price list."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self._card: dict | None = None
        self._depth = 0
        self._field: str | None = None
        self._option: str | None = None

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        cls = attr.get("class") or ""
        if self._card is None:
            if tag == "li" and "flex-col" in cls.split():
                self._card = {"href": None, "badges": [], "category": "",
                              "name": "", "price": "", "options": []}
                self._depth = 1
            return
        if tag == "li":
            self._depth += 1
        if tag == "a" and self._card["href"] is None:
            self._card["href"] = attr.get("href")
        elif tag == "span" and "absolute" in cls.split():
            self._card["badges"].append("")
            self._field = "badge"
        elif tag == "p" and "mt-3" in cls.split():
            self._field = "category"
        elif tag == "h3":
            self._field = "name"
        elif tag == "p" and "text-xl" in cls.split():
            self._field = "price"
        elif tag == "option":
            self._option = attr.get("value") or ""
            self._card["options"].append([self._option, ""])

    def handle_endtag(self, tag):
        if self._card is None:
            return
        if tag == "li":
            self._depth -= 1
            if self._depth == 0:
                self.cards.append(self._card)
                self._card = None
            return
        if tag in ("span", "p", "h3"):
            self._field = None
        elif tag == "option":
            self._option = None

    def handle_data(self, data):
        if self._card is None:
            return
        if self._option is not None:
            self._card["options"][-1][1] += data
        elif self._field == "badge":
            self._card["badges"][-1] += data
        elif self._field in ("category", "name", "price"):
            self._card[self._field] += data


def _rsc_rows(html: str) -> dict[str, object]:
    chunks = []
    for match in re.finditer(r"<script>self\.__next_f\.push\((\[.*?\])\)</script>",
                             html, re.S):
        try:
            item = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise CollectionError("invalid embedded payload chunk") from exc
        if len(item) == 2 and item[0] == 1 and isinstance(item[1], str):
            chunks.append(item[1])
    rows: dict[str, object] = {}
    for line in "".join(chunks).split("\n"):
        match = re.match(r"^([0-9a-f]+):(.*)$", line)
        if not match:
            continue
        try:
            rows[match.group(1)] = json.loads(match.group(2))
        except json.JSONDecodeError:
            continue  # module imports / hints are not data rows
    if "0" not in rows:
        raise CollectionError("embedded payload not found")
    return rows


def _rsc_items(rows: dict[str, object]) -> list[dict]:
    """Return [{slug, name, variants}] for every ``li`` product card."""
    items: list[dict] = []

    def resolve(node, stack):
        if isinstance(node, str):
            match = _REF.fullmatch(node)
            if match and match.group(1) in rows:
                if match.group(1) in stack or len(stack) > 50:
                    raise CollectionError("cyclic embedded payload")
                return resolve(rows[match.group(1)], stack | {match.group(1)})
        return node, stack

    def inner(node, stack, found):
        node, stack = resolve(node, stack)
        if isinstance(node, list):
            if (len(node) >= 4 and node[0] == "$" and node[1] == "h3"
                    and isinstance(node[3], dict)):
                child, _ = resolve(node[3].get("children"), stack)
                found["names"].append(child)
            for child in node:
                inner(child, stack, found)
        elif isinstance(node, dict):
            if "variants" in node:
                found["variants"].append(node["variants"])
            for child in node.values():
                inner(child, stack, found)

    def walk(node, stack):
        # Rows are walked one by one without following references, so every
        # card is seen exactly once wherever the stream placed it.
        if isinstance(node, list):
            if (len(node) >= 4 and node[0] == "$" and node[1] == "li"
                    and isinstance(node[2], str) and isinstance(node[3], dict)
                    and "flex-col" in str(node[3].get("className", "")).split()):
                found = {"names": [], "variants": []}
                inner(node[3], stack, found)
                if len(found["names"]) != 1 or len(found["variants"]) > 1:
                    raise CollectionError(f"ambiguous embedded card: {node[2]}")
                items.append({"slug": node[2], "name": found["names"][0],
                              "variants": found["variants"][0] if found["variants"] else []})
                return
            for child in node:
                walk(child, stack)
        elif isinstance(node, dict):
            for child in node.values():
                walk(child, stack)

    for row_id, row in rows.items():
        walk(row, frozenset({row_id}))
    return items


def _parse_variants(variants: object, slug: str) -> list[tuple[str, object]]:
    if not isinstance(variants, list):
        raise ScopeIntegrityError(f"invalid variants: {slug}")
    parsed = []
    for variant in variants:
        if (not isinstance(variant, dict) or not isinstance(variant.get("label"), str)
                or not isinstance(variant.get("id"), str)):
            raise ScopeIntegrityError(f"invalid variant: {slug}")
        parsed.append((variant["id"], variant["label"].strip(), variant.get("buybackPrice")))
    return parsed


def _check_rendered(card: dict, variants: list[tuple[str, str, object]], slug: str) -> None:
    """The rendered HTML must show the same options and prices as the payload."""
    options = [(value, re.sub(r"\s+", " ", text).strip()) for value, text in card["options"]]
    if options:
        if [value for value, _ in options] != [ident for ident, _, _ in variants]:
            raise ScopeIntegrityError(f"rendered options disagree: {slug}")
        for (_, text), (_, label, price) in zip(options, variants):
            shown = text[len(label):].strip().lstrip("￥") if text.startswith(label) else None
            if shown is None or (type(price) is int and price > 0
                                 and parse_price(shown) != price):
                raise ScopeIntegrityError(f"rendered options disagree: {slug}")
    # The card's headline is the highest buyback price among the conditions (the store
    # lists the higher one first almost always; when a lower one comes first, e.g. a
    # with-shrink price below the no-shrink one, the headline still shows the highest).
    prices = [price for _, _, price in variants if type(price) is int and price > 0]
    if prices and parse_price(card["price"].strip().lstrip("￥")) != max(prices):
        raise ScopeIntegrityError(f"headline price disagrees: {slug}")


def _box_name(raw_name: str) -> str | None:
    """Return the BOX name without 『』 and the series-code suffix, or None."""
    match = BOX_NAME.match(raw_name.strip())
    if not match:
        return None
    name = match.group("name").strip()
    folded = unicodedata.normalize("NFKC", name).casefold()
    if not name or any(term in folded for term in EXCLUDED_TERMS):
        return None
    return normalize_name(name)


def _classify_other(raw_name: str, category: str) -> tuple[str, str]:
    """Category and reason for a card that is not a single Pokemon BOX."""
    if category.strip() != CATEGORY_LABEL:
        return OTHER, f"ポケモンカード以外のカテゴリ（{category.strip()}）"
    folded = unicodedata.normalize("NFKC", raw_name).casefold()
    if "カートン" in folded or "ケース" in folded:
        return CARTON, "カートン・ケース（BOX単位ではない）"
    if "パック" in folded or "pack" in folded:
        return PACK, "パック（BOX単位ではない）"
    if "セット" in folded or "デッキ" in folded:
        return SPECIAL_SET, "セット・デッキ（BOX比較の対象外）"
    return OTHER, "BOX名の形式（『名称』(型番)）に一致しない・サプライ等"


def _status(raw_price: object, suspended: bool) -> tuple[int | None, FetchStatus]:
    if suspended:
        return None, FetchStatus.SUSPENDED
    if raw_price is None or raw_price == "" or raw_price == 0 or raw_price == "0":
        return None, FetchStatus.UNAVAILABLE
    if type(raw_price) is int:
        price = parse_price(raw_price)
        if price:
            return price, FetchStatus.SUCCESS
        return None, (FetchStatus.OVER_LIMIT if is_over_limit(raw_price) else FetchStatus.ERROR)
    return None, FetchStatus.ERROR


class MasaiCollector:
    def __init__(self, *, fetcher: PoliteFetcher | None = None,
                 now: Callable[[], datetime] = utc_now) -> None:
        self.fetcher = fetcher or PoliteFetcher(accept="text/html")
        self.now = now

    def _cards(self, html: str) -> list[tuple[dict, dict]]:
        parser = _CardParser()
        parser.feed(html)
        parser.close()
        cards = parser.cards
        items = _rsc_items(_rsc_rows(html))
        if not cards or len(cards) > MAX_CARDS:
            raise CollectionError(f"empty or oversized price list: {len(cards)} cards")
        slugs = [(c["href"] or "").removeprefix("/products/") for c in cards]
        if slugs != [item["slug"] for item in items]:
            raise CollectionError("rendered cards and embedded payload disagree")
        if len(set(slugs)) != len(slugs):
            raise CollectionError("duplicate product slug")
        for card, item in zip(cards, items):
            if card["name"].strip() != item["name"]:
                raise CollectionError(f"card name mismatch: {item['slug']}")
        return list(zip(cards, items))

    def collect_with_report(self) -> CollectionResult:
        fetched_at = self.now()
        scope_records: dict[str, list[PriceRecord]] = {scope: [] for scope in SCOPES}
        failures: dict[str, str] = {}
        try:
            html = self.fetcher.get_text(LIST_URL)
            pairs = self._cards(html)
        except (CollectionError, UnicodeDecodeError) as exc:
            return CollectionResult([], {scope: 0 for scope in SCOPES}, fetched_at,
                                    {scope: str(exc) for scope in SCOPES}, [])
        seen: dict[str, set[str]] = {scope: set() for scope in SCOPES}
        raw: list[RawListing] = []

        def break_scope(scope: str, message: str) -> None:
            # Identity corruption: nothing in this scope can be trusted.
            failures.setdefault(scope, message)
            scope_records[scope].clear()

        for card, item in pairs:
            raw_name = card["name"].strip()
            slug = item["slug"]
            source = f"{LIST_URL}#{slug}"
            product_name = (_box_name(raw_name) if card["category"].strip() == CATEGORY_LABEL
                            else None)
            if product_name is None:  # sets, cartons, packs, supplies, other games
                category, note = _classify_other(raw_name, card["category"])
                raw.append(RawListing("masai", raw_name, card["price"].strip(), "",
                                      source, fetched_at, category, note=note,
                                      store_item_id=slug))
                continue
            suspended = any(term in text for text in [raw_name, *card["badges"]]
                            for term in SUSPENDED_TERMS)
            try:
                variants = _parse_variants(item["variants"], slug)
                _check_rendered(card, variants, slug)
            except ScopeIntegrityError as exc:
                for scope in SCOPES:
                    break_scope(scope, str(exc))
                continue
            labels = [label for _, label, _ in variants]
            for _, label, price in variants:
                if label not in CONDITION_LABELS:
                    raw.append(RawListing("masai", raw_name, price, label, source, fetched_at,
                                          TARGET_BOX,
                                          product_name=product_name,
                                          note="対象外の状態ラベル（シュリンク付き／無し以外）",
                                          store_item_id=slug))
            for store_label, scope in CONDITION_LABELS.items():
                if scope in failures or store_label not in labels:
                    continue
                if labels.count(store_label) > 1 or product_name in seen[scope]:
                    break_scope(scope, f"duplicate product in {scope}: {product_name}")
                    continue
                seen[scope].add(product_name)
                raw_price = next(p for _, label, p in variants if label == store_label)
                price, status = _status(raw_price, suspended)
                record = make_record(
                    shop_id="masai", raw_name=raw_name, product_name=product_name,
                    game_type="pokemon", product_type="box", raw_condition=scope,
                    price=price, fetched_at=fetched_at, source_url=LIST_URL,
                    status=status)
                scope_records[scope].append(record)
                raw.append(raw_from_record(record, raw_price,
                                           note=f"店舗表記: {store_label}" if status ==
                                           FetchStatus.SUCCESS else "", store_item_id=slug))
        records = [record for scope in SCOPES for record in scope_records[scope]]
        counts = {scope: len(scope_records[scope]) for scope in SCOPES}
        for scope in SCOPES:
            if not scope_records[scope] and scope not in failures:
                failures[scope] = f"no products found for {scope}"
        if records:
            validate_batch(records)
        updated_at, updated_text = store_updated(html)
        return CollectionResult(records, counts, fetched_at, failures, raw,
                                updated_at, updated_text)

    def collect(self) -> list[PriceRecord]:
        result = self.collect_with_report()
        if result.failures:
            raise CollectionError("; ".join(result.failures.values()))
        return result.records


def main() -> int:
    return run_cli(MasaiCollector, "Read トレカマサイ's published Pokemon BOX prices")


if __name__ == "__main__":
    raise SystemExit(main())
