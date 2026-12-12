"""Read Pokemon BOX buyback prices from Homura's public product listing API.

This module stores published prices unchanged. It never calculates our offer.
"""

import json
import re
import time
from datetime import datetime, timezone
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collectors.common import (OTHER, CollectionError, CollectionResult,  # noqa: F401
                               RawListing, ScopeIntegrityError, is_over_limit,
                               raw_from_record,
                               record_dict, run_cli)
from pokemon_box.models import FetchStatus, PriceRecord, make_record
from pokemon_box.normalize import normalize_name
from pokemon_box.safety import validate_batch


API_BASE = "https://api.kaitori-homura.com/api/v1/products"
CATEGORIES = {128: "シュリンクあり", 129: "シュリンクなし"}
MAX_PAGES = 20
MIN_INTERVAL_SECONDS = 1.0
MAX_ATTEMPTS = 3


def _published_name(raw_name: str, category_id: int) -> str:
    if category_id == 128:
        pattern = r"^【BOX】\s*"
    else:
        pattern = r"^【シュリンク(?:無し|なし)BOX】\s*"
    name = re.sub(pattern, "", raw_name, flags=re.IGNORECASE).strip()
    if name == raw_name.strip() or not name or re.fullmatch(r"(?:A?\d{10,16})", name):
        raise CollectionError(f"unexpected product name in category {category_id}: {raw_name!r}")
    return normalize_name(name)


def _default_fetch(url: str) -> dict:
    request = Request(url, headers={"Accept": "application/json",
                                    "User-Agent": "pokemon-box/1.0 (price research)"})
    with urlopen(request, timeout=20) as response:
        return json.load(response)


class HomuraCollector:
    def __init__(self, *, fetch_json: Callable[[str], dict] = _default_fetch,
                 sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 interval_seconds: float = MIN_INTERVAL_SECONDS,
                 max_attempts: int = MAX_ATTEMPTS) -> None:
        if interval_seconds < MIN_INTERVAL_SECONDS or not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise ValueError("unsafe request interval or retry limit")
        self.fetch_json = fetch_json
        self.sleep = sleep
        self.now = now
        self.interval_seconds = interval_seconds
        self.max_attempts = max_attempts
        self._requests = 0

    def _fetch(self, url: str) -> dict:
        for attempt in range(self.max_attempts):
            if self._requests:
                self.sleep(self.interval_seconds if attempt == 0 else
                           max(self.interval_seconds, 2 ** attempt))
            self._requests += 1
            try:
                return self.fetch_json(url)
            except HTTPError as exc:
                exc.close()
                if exc.code not in (429, 500, 502, 503, 504):
                    raise CollectionError(f"HTTP {exc.code}: {url}") from exc
                reason = f"HTTP {exc.code}"
            except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                reason = type(exc).__name__
            if attempt == self.max_attempts - 1:
                raise CollectionError(f"request failed after {self.max_attempts} attempts ({reason}): {url}")
        raise AssertionError("unreachable")

    def collect_with_report(self) -> CollectionResult:
        records: list[PriceRecord] = []
        raw: list[RawListing] = []
        counts: dict[str, int] = {}
        failures: dict[str, str] = {}
        self._requests = 0
        fetched_at = self.now()
        for category_id, raw_condition in CATEGORIES.items():
            expected_count = expected_pages = None
            category_records: list[PriceRecord] = []
            seen_ids: set[int] = set()
            seen_names: set[str] = set()
            try:
                for page in range(1, MAX_PAGES + 1):
                    url = f"{API_BASE}?{urlencode({'page': page, 'product_sub_category_id': category_id})}"
                    payload = self._fetch(url)
                    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not isinstance(payload.get("meta"), dict):
                        raise CollectionError(f"invalid response shape: {url}")
                    meta = payload["meta"]
                    count, pages, current = (meta.get("total_count"), meta.get("total_pages"),
                                             meta.get("current_page"))
                    if any(type(n) is not int for n in (count, pages, current)) or count < 0 or pages < 0 or current != page:
                        raise CollectionError(f"invalid pagination metadata: {url}")
                    if page == 1:
                        expected_count, expected_pages = count, pages
                        if count == 0 or pages == 0 or pages > MAX_PAGES:
                            raise CollectionError(f"empty or oversized category {category_id}")
                    elif (count, pages) != (expected_count, expected_pages):
                        raise CollectionError(f"pagination changed during collection: {url}")
                    items = payload["data"]
                    if not items:
                        raise CollectionError(f"empty page in category {category_id}: {url}")
                    for item in items:
                        if not isinstance(item, dict) or not isinstance(item.get("product_sub_category"), dict):
                            raise ScopeIntegrityError(f"invalid product: {url}")
                        sub = item["product_sub_category"]
                        if (type(item.get("id")) is not int or
                            sub.get("id") != category_id or
                            not isinstance(sub.get("product_category"), dict) or
                            sub["product_category"].get("id") != 14 or
                            not isinstance(item.get("name"), str)):
                            raise ScopeIntegrityError(f"unexpected product identity: {url}")
                        try:
                            product_name = _published_name(item["name"], category_id)
                        except CollectionError as exc:
                            raw.append(RawListing("homura", item["name"], item.get("price"),
                                                  raw_condition, url, fetched_at, OTHER,
                                                  note=f"商品名の形式が想定外: {exc}",
                                                  store_item_id=str(item["id"])))
                            raise ScopeIntegrityError(str(exc)) from exc
                        if item["id"] in seen_ids or product_name in seen_names:
                            raise ScopeIntegrityError(f"duplicate product in category {category_id}: {product_name}")
                        seen_ids.add(item["id"])
                        seen_names.add(product_name)
                        raw_price = item.get("price")
                        if raw_price is None or raw_price == "" or type(raw_price) is int and raw_price == 0 or raw_price == "0":
                            price, status = None, FetchStatus.UNAVAILABLE
                        elif type(raw_price) is int and 0 < raw_price < 10_000_000:
                            price, status = raw_price, FetchStatus.SUCCESS
                        elif is_over_limit(raw_price):
                            price, status = None, FetchStatus.OVER_LIMIT
                        else:
                            price, status = None, FetchStatus.ERROR
                        record = make_record(
                            shop_id="homura", raw_name=item["name"],
                            product_name=product_name, game_type="pokemon",
                            product_type="box", raw_condition=raw_condition,
                            price=price, fetched_at=fetched_at, source_url=url,
                            status=status)
                        category_records.append(record)
                        raw.append(raw_from_record(record, raw_price,
                                                   store_item_id=str(item["id"])))
                    if page == expected_pages:
                        break
                if len(category_records) != expected_count:
                    raise CollectionError(f"incomplete category {category_id}: expected {expected_count}, got {len(category_records)}")
            except ScopeIntegrityError as exc:
                category_records.clear()
                failures[raw_condition] = str(exc)
            except CollectionError as exc:
                failures[raw_condition] = str(exc)
            records.extend(category_records)
            counts[raw_condition] = len(category_records)
        if records:
            validate_batch(records)
        return CollectionResult(records, counts, fetched_at, failures, raw)

    def collect(self) -> list[PriceRecord]:
        result = self.collect_with_report()
        if result.failures:
            raise CollectionError("; ".join(result.failures.values()))
        return result.records


_record_dict = record_dict  # kept for existing callers


def main() -> int:
    return run_cli(HomuraCollector, "Read Homura's published Pokemon BOX prices")


if __name__ == "__main__":
    raise SystemExit(main())
