"""Added categories: Pokémon sealed sets and One Piece booster BOXes.

Collected apart from the Pokémon BOX collectors and never published to
BOX価格比較 here (the comparison sheets for these categories need the
operator's approval first).  A PriceRecord is made only when the store itself
states the condition that a price group means:

* ポケカのセット系 (pokemon/special_set): first price = 未開封.  Sets sold with
  another condition (輸送箱未開封, バラセット, 外装開封, シュリンクなし …) are a
  different thing and are kept as raw data only, never merged into 未開封.
* ワンピースBOX (one_piece/box): first = テープ付き / テープ未カット, second =
  テープカット.  A plain 「未開封」 or a price with no condition (北斎) does not
  say whether the tape is uncut, so it is raw data only (approval pending).

Products are keyed by the series code for One Piece (OP-18, EB-02, PRB-01),
read from the product name only.  Listings outside these categories (packs,
cartons, singles, other games) are kept as raw data, as before.
"""
import re
import unicodedata
from datetime import datetime
from typing import Callable
from urllib.parse import urlencode

from collectors import hokusai as _hokusai
from collectors import lounge as _lounge
from collectors import masai as _masai
from collectors.common import (CARTON, ONE_PIECE_BOX, OTHER, OVERSEAS, PACK, SPECIAL_BOX,
                               SPECIAL_SET, START_DECK, STARTER_SET, CollectionError,
                               CollectionResult, PoliteFetcher, RawListing,
                               ScopeIntegrityError, is_over_limit, parse_price,
                               raw_from_record, utc_now)
from collectors.homura import API_BASE, MAX_PAGES, HomuraCollector
from pokemon_box.models import FetchStatus, PriceRecord, make_record
from pokemon_box.safety import validate_batch

SET_KINDS = (SPECIAL_BOX, SPECIAL_SET, START_DECK, STARTER_SET)
SETS, ONE_PIECE = "ポケカセット", "ワンピースBOX"   # count / failure scopes

# --- classification ----------------------------------------------------------
_NON_POKEMON = re.compile(r"ワンピース|ONE\s*PIECE|ルフィ|遊戯王|ヴァイス|UNION\s*ARENA|"
                          r"ドラゴンボール|デジモン|カードダス", re.I)
_OVERSEAS = re.compile(r"海外|英語版|韓国|中国|簡体|繁体|台湾|English|Korean|Chinese", re.I)
_NOT_SEALED = re.compile(r"シングル|最低保証|PSA|鑑定|プロモ(?!.*セット)|スリーブ")
_PACK = re.compile(r"未開封パック|[(（]\s*\d*\s*パック\s*[)）]|バラパック|プロモパック|ハーフデッキ")
_CARTON = re.compile(r"カートン|(?<!アタッシュ)ケース(?!セット)")
_SPECIAL_BOX = re.compile(r"スペシャル\s*BOX", re.I)
_SET = re.compile(r"セット|デッキ|GOLDEN\s*BOX|FUTURISTIC|コレクター\s*ボックス|トレーナー\s*BOX|"
                  r"デッキビルド\s*BOX|切手\s*BOX|記念|ポケセン|ポケモンセンター|プレミアム(?:\s|$)|"
                  r"カードファイル|ワールドチャンピオンシップ|WCS", re.I)
# A condition other than plain 未開封: kept apart (never merged into 未開封).
STATE_TERMS = (
    ("輸送箱未開封", re.compile(r"輸送箱未開封|(?:ポケセン)?段ボール未開封|配送箱未開封")),
    ("輸送箱開封済み", re.compile(r"段ボール開封済み|輸送箱開封")),
    ("バラセット", re.compile(r"バラセット")),
    ("外装開封", re.compile(r"外装開封|外箱開封")),
    ("内容物未開封", re.compile(r"内容物未開封|中身未開封")),
    ("シュリンクなし", re.compile(r"シュリンク(?:なし|無し|無)(?!.*有)|ペリペリ無し")),
    # A store's own bundle of separately sold items (e.g. ホムラ【プロモセット】
    # 30th プロモ9種セット): no official product to compare with.
    ("店舗独自の組合せ", re.compile(r"【プロモセット】|プロモ\s*\d+\s*種\s*セット")),
)
_SERIES = re.compile(r"(?<![A-Z0-9])(OP|EB|PRB)-?(\d{1,2})(?!\d)")


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def classify_set(name: str) -> str:
    """Category of a listing found among a store's set products (never 対象BOX)."""
    value = _nfkc(name)
    if _NON_POKEMON.search(value):
        return OTHER
    if _OVERSEAS.search(value):
        return OVERSEAS
    if _NOT_SEALED.search(value):
        return OTHER
    if "スタートデッキ" in value:
        return START_DECK
    if "スターターセット" in value:
        return STARTER_SET
    if _PACK.search(value):
        return PACK
    if _CARTON.search(value):
        return CARTON
    if _SPECIAL_BOX.search(value):
        return SPECIAL_BOX
    if _SET.search(value):
        return SPECIAL_SET
    return OTHER


def set_state(*texts: str) -> str:
    """'' for plain 未開封, else the condition the store wrote (輸送箱未開封 …)."""
    value = _nfkc(" ".join(t for t in texts if t))
    return next((key for key, pattern in STATE_TERMS if pattern.search(value)), "")


def series_code(name: str) -> str | None:
    """OP-18 / EB-02 / PRB-01 from a product name; None if absent or ambiguous."""
    codes = {f"{prefix}-{int(number):02d}"
             for prefix, number in _SERIES.findall(_nfkc(name).upper())}
    return codes.pop() if len(codes) == 1 else None


def _homura_status(raw_price: object) -> tuple[int | None, FetchStatus]:
    if raw_price is None or raw_price == "" or raw_price == 0 or raw_price == "0":
        return None, FetchStatus.UNAVAILABLE
    if type(raw_price) is int and 0 < raw_price < 10_000_000:
        return raw_price, FetchStatus.SUCCESS
    return None, FetchStatus.OVER_LIMIT if is_over_limit(raw_price) else FetchStatus.ERROR


def _text_status(raw_price: object) -> tuple[int | None, FetchStatus]:
    """Status of a published price given as a number or text (no value invented)."""
    if isinstance(raw_price, str) and ("停止" in raw_price or "休止" in raw_price):
        return None, FetchStatus.SUSPENDED
    if raw_price is None or (isinstance(raw_price, str) and raw_price.strip() in ("", "0", "-")) \
            or raw_price == 0:
        return None, FetchStatus.UNAVAILABLE
    price = parse_price(raw_price)
    if price:
        return price, FetchStatus.SUCCESS
    return None, FetchStatus.OVER_LIMIT if is_over_limit(raw_price) else FetchStatus.ERROR


def _set_record(shop_id, raw_name, raw_price, store_label, url, fetched_at, item_id,
                note_prefix=""):
    """(record or None, RawListing) for one listing among a store's set products."""
    kind = classify_set(raw_name)
    state = set_state(raw_name, store_label)
    if kind not in SET_KINDS:
        return None, RawListing(shop_id, raw_name, raw_price, store_label, url, fetched_at, kind,
                                note="セット系以外（比較の対象外）", store_item_id=item_id)
    if state:
        return None, RawListing(shop_id, raw_name, raw_price, store_label, url, fetched_at, kind,
                                note=f"状態「{state}」の商品。未開封とは別扱い（比較しない・要承認）",
                                store_item_id=item_id)
    price, status = _text_status(raw_price)
    record = make_record(shop_id=shop_id, raw_name=raw_name, game_type="pokemon",
                         product_type="special_set", raw_condition="未開封", price=price,
                         fetched_at=fetched_at, source_url=url, status=status)
    listing = raw_from_record(record, raw_price, note=f"{note_prefix}店舗表記: {store_label}",
                              store_item_id=item_id)
    return record, RawListing(**{**listing.__dict__, "category": kind})


def _one_piece_record(shop_id, raw_name, code, raw_price, store_label, url, fetched_at,
                      item_id, status=None):
    """Record when the store's label states the tape condition, else raw only."""
    condition = {"テープ付": "テープ付", "テープ付き": "テープ付き", "テープ未カット": "テープ未カット",
                 "テープカット": "テープカット"}.get(store_label)
    if condition is None:
        return None, RawListing(shop_id, raw_name, raw_price, store_label, url, fetched_at,
                                ONE_PIECE_BOX, note="テープの状態が明示されていないため比較しない（要承認）",
                                store_item_id=item_id)
    price, state = status or _text_status(raw_price)
    record = make_record(shop_id=shop_id, raw_name=raw_name, product_name=code,
                         game_type="one_piece", product_type="box", raw_condition=condition,
                         price=price, fetched_at=fetched_at, source_url=url, status=state)
    listing = raw_from_record(record, raw_price, store_item_id=item_id)
    return record, RawListing(**{**listing.__dict__, "category": ONE_PIECE_BOX})


def _unique(records: list[PriceRecord], scope: str, failures: dict) -> list[PriceRecord]:
    """A product twice in one price group means the list is not trustworthy."""
    seen = set()
    for r in records:
        key = (r.product_name, r.price_group)
        if key in seen:
            failures[scope] = f"duplicate product in {scope}: {r.product_name}"
            return []
        seen.add(key)
    return records


# --- stores -------------------------------------------------------------------
class HomuraExtra(HomuraCollector):
    """ホムラ API: 130 スペシャルセット, 132 ワンピース 未開封BOX (confirmed in
    /api/v1/product_categories on 2026-12-12; 133 カートン and 160 その他 are not BOXes)."""
    SUBS = {130: SETS, 132: ONE_PIECE}

    def _items(self, sub: int) -> list[dict]:
        items, expected = [], None
        for page in range(1, MAX_PAGES + 1):
            url = f"{API_BASE}?{urlencode({'page': page, 'product_sub_category_id': sub})}"
            payload = self._fetch(url)
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) \
                    or not isinstance(payload.get("meta"), dict):
                raise CollectionError(f"invalid response shape: {url}")
            meta = payload["meta"]
            count, pages, current = (meta.get("total_count"), meta.get("total_pages"),
                                     meta.get("current_page"))
            if any(type(n) is not int for n in (count, pages, current)) or current != page:
                raise CollectionError(f"invalid pagination metadata: {url}")
            if expected is None:
                expected = (count, pages)
                if count == 0 or pages == 0 or pages > MAX_PAGES:
                    raise CollectionError(f"empty or oversized category {sub}")
            elif (count, pages) != expected:
                raise CollectionError(f"pagination changed during collection: {url}")
            for item in payload["data"]:
                sub_info = item.get("product_sub_category") if isinstance(item, dict) else None
                if not isinstance(sub_info, dict) or sub_info.get("id") != sub \
                        or type(item.get("id")) is not int or not isinstance(item.get("name"), str):
                    raise ScopeIntegrityError(f"unexpected product identity: {url}")
                items.append(item)
            if page == pages:
                break
        if len(items) != expected[0]:
            raise CollectionError(f"incomplete category {sub}: expected {expected[0]}, got {len(items)}")
        return items

    def collect_with_report(self) -> CollectionResult:
        self._requests = 0
        fetched_at = self.now()
        records, raw, counts, failures = [], [], {}, {}
        for sub, scope in self.SUBS.items():
            scoped = []
            try:
                for item in self._items(sub):
                    raw_name, raw_price = item["name"], item.get("price")
                    notes = (item.get("notes") or "").splitlines()
                    label = notes[0].strip() if notes else ""
                    url = f"{API_BASE}?{urlencode({'page': 1, 'product_sub_category_id': sub})}"
                    item_id = str(item["id"])
                    if sub == 130:
                        if "未開封" not in label and not set_state(raw_name, label):
                            raw.append(RawListing("homura", raw_name, raw_price, label, url,
                                                  fetched_at, classify_set(raw_name),
                                                  note="未開封と明示されていないため比較しない",
                                                  store_item_id=item_id))
                            continue
                        record, listing = _set_record("homura", raw_name, raw_price, label, url,
                                                      fetched_at, item_id)
                    else:
                        name = re.sub(r"^【BOX】\s*", "", raw_name).strip()
                        code = series_code(name)
                        if code is None:
                            raw.append(RawListing("homura", raw_name, raw_price, label, url,
                                                  fetched_at, OTHER, note="型番を特定できない",
                                                  store_item_id=item_id))
                            continue
                        tape = "テープ付" if "テープ付" in label else label
                        record, listing = _one_piece_record(
                            "homura", raw_name, code, raw_price, tape, url, fetched_at, item_id,
                            status=_homura_status(raw_price))
                    raw.append(listing)
                    if record is not None:
                        scoped.append(record)
                scoped = _unique(scoped, scope, failures)
            except CollectionError as exc:
                failures[scope] = str(exc)
                scoped = []
            records += scoped
            counts[scope] = len(scoped)
        if records:
            validate_batch(records)
        return CollectionResult(records, counts, fetched_at, failures, raw)


class MasaiExtra(_masai.MasaiCollector):
    """マサイ: one-piece-card (labels テープ付き / テープカット) and
    pokemon-supply (label 「通常」 does not say 未開封: raw data only)."""
    ONE_PIECE_URL = "https://www.masai-tcg.com/products?category=one-piece-card"
    SUPPLY_URL = "https://www.masai-tcg.com/products?category=pokemon-supply"
    _NAME = re.compile(r"^(?P<name>.+?)【(?P<code>[^【】]+)】$")

    def collect_with_report(self) -> CollectionResult:
        fetched_at = self.now()
        records, raw, counts, failures = [], [], {}, {}
        updated = ("", "")
        for scope, url in ((ONE_PIECE, self.ONE_PIECE_URL), (SETS, self.SUPPLY_URL)):
            scoped = []
            try:
                html = self.fetcher.get_text(url)
                updated = updated if updated[0] else _masai.store_updated(html)
                for card, item in self._cards(html):
                    raw_name, slug = card["name"].strip(), item["slug"]
                    source = f"{url}#{slug}"
                    suspended = any(term in text for text in [raw_name, *card["badges"]]
                                    for term in _masai.SUSPENDED_TERMS)
                    variants = _masai._parse_variants(item["variants"], slug)
                    _masai._check_rendered(card, variants, slug)
                    if scope == SETS:
                        for ident, label, price in variants:
                            raw.append(RawListing("masai", raw_name, price, label, source,
                                                  fetched_at, classify_set(raw_name),
                                                  note=f"状態の表示が「{label}」で未開封と明示されていないため比較しない（要確認）",
                                                  store_item_id=ident))
                        continue
                    match = self._NAME.match(_nfkc(raw_name))
                    code = series_code(match.group("code")) if match else None
                    if card["category"].strip() != "ワンピースカード" or code is None:
                        for ident, label, price in variants:
                            raw.append(RawListing("masai", raw_name, price, label, source,
                                                  fetched_at, OTHER, note="ワンピースBOX以外または型番不明",
                                                  store_item_id=ident))
                        continue
                    for ident, label, price in variants:
                        status = (None, FetchStatus.SUSPENDED) if suspended else _masai._status(price, False)
                        record, listing = _one_piece_record("masai", raw_name, code, price, label,
                                                            source, fetched_at, ident, status=status)
                        raw.append(listing)
                        if record is not None:
                            scoped.append(record)
                scoped = _unique(scoped, scope, failures)
            except (CollectionError, UnicodeDecodeError) as exc:
                failures[scope] = str(exc)
                scoped = []
            records += scoped
            counts[scope] = len(scoped)
        if records:
            validate_batch(records)
        return CollectionResult(records, counts, fetched_at, failures, raw, *updated)


class HokusaiExtra:
    """北斎: the 「ワンピースカード」 and 「その他」 sections.  One price per row and
    no condition except the page-wide 「美品」 note, so everything is raw data only."""

    def __init__(self, fetcher: PoliteFetcher | None = None, *,
                 now: Callable[[], datetime] = utc_now) -> None:
        self.fetcher = fetcher or PoliteFetcher(accept="text/html")
        self.now = now

    def collect_with_report(self) -> CollectionResult:
        fetched_at = self.now()
        raw, failures = [], {}
        page = {"updated": ""}
        try:
            page = _hokusai.parse_price_list(self.fetcher.get_text(_hokusai.LIST_URL))
            for cell in page["cells"]:
                name = _hokusai.raw_name(cell)
                if cell["section"] == "ワンピースカード":
                    suffix = _nfkc(cell.get("suffix") or "")
                    code = series_code(suffix) if re.fullmatch(r"\[(OP|EB|PRB)-\d{2}\]", suffix) else None
                    raw.append(RawListing(
                        "hokusai", name, cell["price"], "", _hokusai.LIST_URL, fetched_at,
                        ONE_PIECE_BOX if code else OTHER,
                        product_name=code or "",
                        note=("1価格・テープの状態の表示なし（「美品」の注記のみ）。比較しない（承認待ち）"
                              if code else "ワンピースBOX以外")))
                elif cell["section"] == "その他":
                    raw.append(RawListing(
                        "hokusai", name, cell["price"], "", _hokusai.LIST_URL, fetched_at,
                        classify_set(name),
                        note="状態の表示なし（「美品」の注記のみ）。比較しない（要確認）"))
        except CollectionError as exc:
            failures = {SETS: str(exc), ONE_PIECE: str(exc)}
        updated = page.get("updated") or ""
        return CollectionResult([], {SETS: 0, ONE_PIECE: 0}, fetched_at, failures, raw, updated,
                                f"{updated.replace('-', '/')} 更新" if updated else "")


def lounge_sets(result: CollectionResult) -> CollectionResult:
    """ラウンジ: set products are already in the BOX list fetched for 対象BOX
    (grade 未開封).  Re-read them from that raw data; nothing is fetched again."""
    records, raw = [], []
    for listing in result.raw:
        if listing.category != SPECIAL_SET:
            continue
        record, new = _set_record("lounge", listing.raw_name, listing.raw_price,
                                  listing.raw_condition, listing.source_url, listing.fetched_at,
                                  listing.store_item_id)
        raw.append(new)
        if record is not None:
            records.append(record)
    grade = _lounge.GRADE  # the list the sets are read from
    failures = {SETS: result.failures[grade]} if grade in result.failures else {}
    records = [] if failures else records
    if records:
        validate_batch(records)
    return CollectionResult(records, {SETS: len(records)}, result.fetched_at, failures, raw)


class LoungeExtra:
    def __init__(self, collector=None) -> None:
        self.collector = collector or _lounge.LoungeCollector()

    def collect_with_report(self) -> CollectionResult:
        return lounge_sets(self.collector.collect_with_report())


# --- shared pipeline ------------------------------------------------------------
def category_collector(shop_id: str, box_result: CollectionResult | None):
    """Collector of the added categories for one store (None if it has none).

    ラウンジ's sets come from the BOX list already fetched for 対象BOX, so a
    failed BOX list is a failed set scope (nothing is fetched again)."""
    if shop_id == "homura":
        return HomuraExtra()
    if shop_id == "masai":
        return MasaiExtra()
    if shop_id == "hokusai":
        return HokusaiExtra()
    if shop_id == "lounge":
        class _FromBox:
            def collect_with_report(self_inner) -> CollectionResult:
                if box_result is None:
                    raise CollectionError("BOX一覧の取得に失敗したためセットも取得できない")
                return lounge_sets(box_result)
        return _FromBox()
    return None


def merge_raw(box_raw: list[RawListing], extra_raw: list[RawListing]) -> list[RawListing]:
    """One listing per published row: a row read by both collectors (北斎's
    「その他」, ラウンジ's sets) keeps the category collector's reading."""
    seen = {(x.raw_name, x.source_url, str(x.raw_price)) for x in extra_raw}
    return [x for x in box_raw if (x.raw_name, x.source_url, str(x.raw_price)) not in seen] \
        + list(extra_raw)
