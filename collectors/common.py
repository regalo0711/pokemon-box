"""Shared collection result, errors and polite HTTP access for every store.

Store modules parse their own source and return ``CollectionResult``. They
never write to Sheets; publishing is handled by ``pokemon_box`` export code.
"""

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pokemon_box.models import PriceRecord

USER_AGENT = "pokemon-box/1.0 (price research)"
MIN_INTERVAL_SECONDS = 1.0
MAX_ATTEMPTS = 3
RETRYABLE_HTTP = (429, 500, 502, 503, 504)
MAX_PRICE = 10_000_000


class CollectionError(RuntimeError):
    """A collection scope was incomplete."""


class ScopeIntegrityError(CollectionError):
    """Identity corruption makes every record in the affected scope unsafe."""


# Classification of every listing a store published (raw data export).
TARGET_BOX = "対象BOX"
SPECIAL_SET = "スペシャルセット"
CARTON = "カートン"
PACK = "パック"
OTHER = "その他"
# Added categories (collected by collectors/extra.py; not in BOX価格比較).
SPECIAL_BOX = "スペシャルBOX"
START_DECK = "スタートデッキ"
STARTER_SET = "スターターセット"
ONE_PIECE_BOX = "ワンピースBOX"
OVERSEAS = "海外版"
CATEGORIES = (TARGET_BOX, SPECIAL_SET, CARTON, PACK, OTHER,
              SPECIAL_BOX, START_DECK, STARTER_SET, ONE_PIECE_BOX, OVERSEAS)


@dataclass(frozen=True)
class RawListing:
    """One listing exactly as the store published it, before any matching.

    ``raw_price`` is the published value unchanged (number or text).  The
    judged fields (``product_name``, ``condition``, ``price_group``,
    ``status``) are filled only for listings that became a PriceRecord;
    ``note`` says why a listing was excluded or why its price was not used.
    """
    shop_id: str
    raw_name: str
    raw_price: object
    raw_condition: str
    source_url: str
    fetched_at: datetime
    category: str
    product_name: str = ""
    condition: str = ""
    price_group: str = ""
    status: str = ""
    note: str = ""
    # The store's own identifier of the listing (API id, slug, public id),
    # kept so an unmatched listing can be matched to 商品マスタ later.
    store_item_id: str = ""

    def __post_init__(self) -> None:
        if self.category not in CATEGORIES:
            raise ValueError(f"unknown listing category: {self.category}")


def raw_from_record(record: PriceRecord, raw_price: object, note: str = "",
                    store_item_id: str = "") -> RawListing:
    if not note and record.status.value == "over_limit":
        note = OVER_LIMIT_NOTE
    if not note and record.status.value == "error":
        note = price_error_note(raw_price)
    if not note and record.price_group is None:
        note = "比較対象外の商品状態"
    return RawListing(record.shop_id, record.raw_name, raw_price, record.raw_condition,
                      record.source_url, record.fetched_at, TARGET_BOX,
                      record.product_name, record.condition.value,
                      record.price_group.value if record.price_group else "",
                      record.status.value, note, store_item_id)


def is_over_limit(raw_price: object) -> bool:
    """True for a readable yen amount at or above the safety cap."""
    import re
    import unicodedata
    if type(raw_price) is int:
        return raw_price >= MAX_PRICE
    if not isinstance(raw_price, str):
        return False
    text = unicodedata.normalize("NFKC", raw_price).strip()
    text = re.sub(r"^[¥\\]\s*", "", text)
    text = re.sub(r"\s*円$", "", text).replace(",", "").strip()
    return bool(re.fullmatch(r"\d+", text)) and int(text) >= MAX_PRICE


OVER_LIMIT_NOTE = f"安全上限による除外（掲載価格が{MAX_PRICE:,}円以上。原データに保存）"


def price_error_note(raw_price: object) -> str:
    """Why a published price was not used (the value itself is kept as is)."""
    import re
    import unicodedata
    text = unicodedata.normalize("NFKC", str(raw_price)).replace(",", "").strip()
    text = re.sub(r"^[¥\\]\s*|\s*円$", "", text)
    if re.fullmatch(r"\d+", text) and int(text) >= MAX_PRICE:
        return f"掲載価格が安全上限（{MAX_PRICE:,}円未満）を超えるため未採用"
    return "価格の形式を読み取れないため未採用"


@dataclass(frozen=True)
class CollectionResult:
    """Records plus per-condition counts and failures.

    ``counts`` and ``failures`` are keyed by the store's raw condition label
    (for Pokemon BOX: "シュリンクあり" / "シュリンクなし").  A failed key keeps
    any records that were validated before the failure unless the failure is
    a ``ScopeIntegrityError``.
    """
    records: list[PriceRecord]
    counts: dict[str, int]
    fetched_at: datetime
    failures: dict[str, str]
    raw: list[RawListing] = field(default_factory=list)
    # When the store itself shows when its price list was updated: the text as
    # displayed and its value at the precision shown (a date stays a date).
    # Empty when the store shows nothing; never filled from fetched_at.
    store_updated_at: str = ""
    store_updated_text: str = ""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_price(text: object) -> int | None:
    """Return a positive yen integer from a published price, else None.

    Accepts ints and strings such as "12,000円" / "¥12,000" / "12000".
    Zero, blanks, ranges and anything with other text return None so callers
    can decide between unavailable and error without inventing a value.
    """
    import re
    import unicodedata

    if type(text) is int:
        return text if 0 < text < MAX_PRICE else None
    if not isinstance(text, str):
        return None
    value = unicodedata.normalize("NFKC", text).strip()
    value = re.sub(r"^[¥\\]\s*", "", value)
    value = re.sub(r"\s*円$", "", value).replace(",", "").strip()
    if not re.fullmatch(r"\d{1,8}", value):
        return None
    number = int(value)
    return number if 0 < number < MAX_PRICE else None


class PoliteFetcher:
    """Sequential HTTP GET with >=1s spacing and bounded retries."""

    def __init__(self, *, opener: Callable[[str], bytes] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 interval_seconds: float = MIN_INTERVAL_SECONDS,
                 max_attempts: int = MAX_ATTEMPTS,
                 accept: str = "text/html,application/json") -> None:
        if interval_seconds < MIN_INTERVAL_SECONDS or not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise ValueError("unsafe request interval or retry limit")
        self.opener = opener or self._urlopen
        self.sleep = sleep
        self.interval_seconds = interval_seconds
        self.max_attempts = max_attempts
        self.accept = accept
        self.requests = 0

    def _urlopen(self, url: str) -> bytes:
        request = Request(url, headers={"Accept": self.accept, "User-Agent": USER_AGENT})
        with urlopen(request, timeout=20) as response:
            return response.read()

    def get(self, url: str) -> bytes:
        for attempt in range(self.max_attempts):
            if self.requests:
                self.sleep(self.interval_seconds if attempt == 0 else
                           max(self.interval_seconds, 2 ** attempt))
            self.requests += 1
            try:
                return self.opener(url)
            except HTTPError as exc:
                exc.close()
                if exc.code not in RETRYABLE_HTTP:
                    raise CollectionError(f"HTTP {exc.code}: {url}") from exc
                reason = f"HTTP {exc.code}"
            except (URLError, TimeoutError, OSError) as exc:
                reason = type(exc).__name__
            if attempt == self.max_attempts - 1:
                raise CollectionError(
                    f"request failed after {self.max_attempts} attempts ({reason}): {url}")
        raise AssertionError("unreachable")

    def get_text(self, url: str, encoding: str = "utf-8") -> str:
        return self.get(url).decode(encoding, errors="strict")

    def get_json(self, url: str):
        try:
            return json.loads(self.get(url))
        except json.JSONDecodeError as exc:
            raise CollectionError(f"invalid JSON: {url}") from exc


def record_dict(record: PriceRecord) -> dict:
    data = asdict(record)
    data["fetched_at"] = record.fetched_at.isoformat()
    return data


def run_cli(make_collector, description: str) -> int:
    """Shared read-only CLI: print or save one store's records as JSON/CSV."""
    import argparse
    import csv
    import sys
    from dataclasses import fields
    from pathlib import Path

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    parser.add_argument("--output", type=Path, help="write result to this local file")
    args = parser.parse_args()
    collector = make_collector()
    try:
        result = collector.collect_with_report()
    except CollectionError as exc:
        print(f"collection failed: {exc}", file=sys.stderr)
        return 1
    rows = [record_dict(record) for record in result.records]
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        stream = args.output.open("w", encoding="utf-8", newline="")
    else:
        stream = sys.stdout
    try:
        if args.format == "json":
            json.dump(rows, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        else:
            writer = csv.DictWriter(stream, fieldnames=(list(rows[0]) if rows else
                                                         [f.name for f in fields(PriceRecord)]))
            writer.writeheader()
            writer.writerows(rows)
    finally:
        if args.output:
            stream.close()
    excluded = getattr(collector, "excluded", None)
    print(f"collected {len(rows)} records: {result.counts}; "
          + (f"excluded: {excluded}; " if excluded else "")
          + f"scope failures: {result.failures}", file=sys.stderr)
    return 0 if rows else 1
