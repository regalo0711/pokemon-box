"""Official Pokémon card product list (pokemon-card.com) and new-product detection.

Source: the official product search page ``/products/index.html`` loads its
list from the same site's ``/products/resultAPI.php`` (JSON, 20 products a
page, ``page=N``).  robots.txt does not exist (404) and the site policy
(``/policy.html``) restricts copying/redistributing content, not reading it,
so this module reads only factual fields (name, type, release date, links)
and never stores images or descriptions.  Access is sequential with a
delay of at least 2 seconds and a generic User-Agent.

Nothing here writes to Sheets or raises into the price pipeline: fetch
failures come back as a result dict with ``status`` "error"/"partial".

Record fields (None when the official site does not publish the value):
  official_name, short_name, game, product_type, series_code, release_date,
  release_date_status, other_dates, jan_code, official_url, first_seen,
  last_checked, raw_category_label, title_genre, category ("box" /
  "pokemon_sets" / None), category_label (BOX/ポケカセット/対象外),
  exclude_reason, ambiguity, pokemon_center_url, card_list_url, official_key
"""

from __future__ import annotations

import html
import json
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

from .master_registry import recent_auto_problem, series_prefix
from .normalize import loose_match_key, normalize_name

BASE_URL = "https://www.pokemon-card.com"
RESULT_API = BASE_URL + "/products/resultAPI.php"
SEARCH_PAGE = BASE_URL + "/products/index.html"
USER_AGENT = "pokemon-box/1.0 (product info check)"
MIN_DELAY_SECONDS = 2.0
DEFAULT_DELAY_SECONDS = 2.5
MAX_PAGES_PER_TYPE = 30  # all-years expansion list is 10 pages (2026-12)
JST = timezone(timedelta(hours=9))

# productType query values -> label shown by the site.
API_PRODUCT_TYPES = {
    "expansion": "拡張パック",
    "construction": "構築デッキ",
    "others": "その他の商品",
    "peripheral": "周辺グッズ",
}
# Supplies (peripheral) are never comparison targets, so they are not fetched.
DEFAULT_FETCH_TYPES = ("expansion", "construction", "others")

# ``category`` uses the values agreed with master_registry (CATEGORY_KINDS):
# "box" = ポケカBOX, "pokemon_sets" = ポケカセット, None = out of scope.
# ``category_label`` keeps the Japanese word for reports.
CATEGORY_BOX = "box"
CATEGORY_SET = "pokemon_sets"
CATEGORY_EXCLUDED = None
CATEGORY_LABELS = {CATEGORY_BOX: "BOX", CATEGORY_SET: "ポケカセット", CATEGORY_EXCLUDED: "対象外"}

STATUS_CONFIRMED = "確定"
STATUS_UNDECIDED = "未定"
STATUS_UNKNOWN = "不明"


# ---------------------------------------------------------------- fetching


def _default_opener(url: str) -> bytes:
    request = Request(url, headers={"Accept": "application/json",
                                    "User-Agent": USER_AGENT})
    with urlopen(request, timeout=20) as response:
        return response.read()


def api_url(product_type: str, page: int = 1, date_lower: date | None = None) -> str:
    params = {"productType": product_type}
    if date_lower is not None:
        params.update(dateLowerY=date_lower.year, dateLowerM=date_lower.month,
                      dateLowerD=date_lower.day)
    if page > 1:
        params["page"] = page
    return RESULT_API + "?" + urlencode(params)


def raw_file_name(product_type: str, page: int, date_lower: date | None = None) -> str:
    """File name of a saved resultAPI page (a date-limited list never
    overwrites the full one)."""
    since = f"_from{date_lower.strftime('%Y%m%d')}" if date_lower else ""
    return f"resultAPI_{product_type}{since}_p{page}.json"


def raw_dir_opener(raw_dir: str | Path) -> Callable[[str], bytes]:
    """Opener that answers from pages saved by ``raw_dir`` (offline re-parse,
    no network).  A missing page raises FileNotFoundError, which the fetch
    reports like any other failure."""
    base = Path(raw_dir)

    def opener(url: str) -> bytes:
        query = parse_qs(urlparse(url).query)
        lower = None
        if "dateLowerY" in query:
            lower = date(int(query["dateLowerY"][0]), int(query["dateLowerM"][0]),
                         int(query["dateLowerD"][0]))
        name = raw_file_name(query["productType"][0], int(query.get("page", ["1"])[0]), lower)
        return (base / name).read_bytes()
    return opener


def parse_api_page(payload: bytes | str) -> dict:
    """Decode one resultAPI page; raise ValueError on an unexpected shape."""
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    data = json.loads(payload)
    if not isinstance(data, dict) or "products" not in data:
        raise ValueError("resultAPI の応答に products がない")
    if data.get("result") not in (1, "1"):
        raise ValueError(f"resultAPI がエラーを返した: {data.get('errMsg') or data.get('result')}")
    products = data["products"]
    if not isinstance(products, list) or not all(isinstance(p, dict) for p in products):
        raise ValueError("resultAPI の products が一覧ではない")
    for key in ("thisPage", "maxPage", "hitCnt"):
        if products and not isinstance(data.get(key), int):
            raise ValueError(f"resultAPI の {key} が数値ではない")
    return data


def fetch_official_products(product_types: Iterable[str] = DEFAULT_FETCH_TYPES, *,
                            date_lower: date | None = None,
                            opener: Callable[[str], bytes] | None = None,
                            sleep: Callable[[float], None] = time.sleep,
                            delay: float = DEFAULT_DELAY_SECONDS,
                            max_pages: int = MAX_PAGES_PER_TYPE,
                            now: datetime | None = None,
                            raw_dir: str | Path | None = None) -> dict:
    """Read every page of the given product types.  Never raises.

    Returns {"status": "ok"|"partial"|"error", "records": [...],
    "errors": [{"product_type", "page", "message"}], "hit_counts": {...},
    "requests": n, "checked_at": iso}.  Records of a type whose pages did not
    all load are dropped (a partial list must not look complete); the other
    types are kept.
    """
    checked_at = (now or datetime.now(JST)).isoformat(timespec="seconds")
    result = {"status": "ok", "records": [], "errors": [], "hit_counts": {},
              "requests": 0, "checked_at": checked_at}
    try:
        delay = max(float(delay), MIN_DELAY_SECONDS)
        opener = opener or _default_opener
        raw_path = Path(raw_dir) if raw_dir else None
        types = list(product_types)
        for product_type in types:
            if product_type not in API_PRODUCT_TYPES:
                result["errors"].append({"product_type": product_type, "page": None,
                                         "message": "未知の商品の種類"})
                continue
            items, error = [], None
            page, max_page = 1, 1
            while page <= max_page:
                if result["requests"]:
                    sleep(delay)
                url = api_url(product_type, page, date_lower)
                result["requests"] += 1
                try:
                    body = opener(url)
                    if raw_path is not None:
                        raw_path.mkdir(parents=True, exist_ok=True)
                        (raw_path / raw_file_name(product_type, page, date_lower)).write_bytes(body)
                    data = parse_api_page(body)
                except Exception as exc:  # network, HTTP, JSON, shape
                    error = f"{type(exc).__name__}: {exc}"
                    break
                if page == 1:
                    max_page = data.get("maxPage") or 0
                    result["hit_counts"][product_type] = data.get("hitCnt") or 0
                    if max_page > max_pages:
                        error = f"ページ数 {max_page} が上限 {max_pages} を超えた"
                        break
                elif data.get("thisPage") != page:
                    error = f"{page} ページ目の応答が thisPage={data.get('thisPage')}"
                    break
                items.extend(data["products"])
                page += 1
            if error is None and len(items) != result["hit_counts"].get(product_type, 0):
                error = (f"件数が合わない（hitCnt={result['hit_counts'].get(product_type)}、"
                         f"取得={len(items)}）")
            if error is not None:
                result["errors"].append({"product_type": product_type, "page": page,
                                         "message": error})
                continue
            for item in items:
                result["records"].append(parse_product(item, checked_at=checked_at,
                                                       api_type=product_type))
        assign_series_codes(result["records"])
        if result["errors"]:
            result["status"] = "partial" if result["records"] else "error"
    except Exception as exc:  # last-resort guard: never raise into the pipeline
        result["status"] = "error"
        result["errors"].append({"product_type": None, "page": None,
                                 "message": f"{type(exc).__name__}: {exc}"})
    return result


DAILY_MAX_PAGES = 5  # per type; 120 days = 1 page each (2026-12-13: 2, 2, 12 hits)


def fetch_recent(today: date | None = None, *, days: int | None = None, **kwargs) -> dict:
    """Cheap daily check: only products released on or after today - days.

    Uses the search's own 発売日 lower bound (dateLowerY/M/D), so a normal
    day costs one request per product type (3; checked 2026-12-13: the
    filtered list equals the full list cut at the same date).  The window equals the
    review window (RECENT_DAYS), so every upcoming and recent product is
    seen.  Products whose 発売日 is still 未定 may not pass a date filter on
    the official side (not verifiable while none exist); the occasional
    full fetch (``fetch_official_products`` without date_lower) covers them
    and reconciles everything else.  Never raises."""
    today = today or run_date(kwargs.get("now"))
    days = RECENT_DAYS if days is None else days
    kwargs.setdefault("max_pages", DAILY_MAX_PAGES)
    result = fetch_official_products(date_lower=today - timedelta(days=days), **kwargs)
    result["date_lower"] = (today - timedelta(days=days)).isoformat()
    return result


# ----------------------------------------------------------------- parsing


# A real HTML tag starts with an ASCII letter (<br>, </span>); official titles
# also carry decoded text in angle brackets (<セブン&アイ・ポケモンセンター限定>)
# that must survive, even when a cleaned name is cleaned again.
_TAG = re.compile(r"<\s*/?\s*[A-Za-z][^<>]*>")


def _unescape(value: str) -> str:
    """Decode HTML entities, also double-encoded ones (&amp;lt; -> <)."""
    for _ in range(3):
        decoded = html.unescape(value)
        if decoded == value:
            break
        value = decoded
    return value


def _clean(text) -> str:
    """Tags removed, entities decoded, NFKC, single spaces.  Idempotent."""
    if text is None:
        return ""
    value = _TAG.sub(" ", str(text))
    value = unicodedata.normalize("NFKC", _unescape(value))
    value = _TAG.sub(" ", value)  # tags that were entity-encoded (&lt;br&gt;)
    return re.sub(r"\s+", " ", value).strip()


_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def parse_release_date(text) -> tuple[str | None, str]:
    """Return (YYYY-MM-DD or None, 確定/未定/不明) from the 発売日 field only."""
    value = _clean(text)
    if not value:
        return None, STATUS_UNKNOWN
    matches = _DATE.findall(value)
    if len(matches) == 1 and not re.search(r"予定|以降|順次|ごろ|頃|上旬|中旬|下旬|延期", value):
        y, m, d = (int(part) for part in matches[0])
        try:
            return date(y, m, d).isoformat(), STATUS_CONFIRMED
        except ValueError:
            return None, STATUS_UNKNOWN
    if re.search(r"未定|予定|ごろ|頃|上旬|中旬|下旬|春|夏|秋|冬|以降|延期", value):
        return None, STATUS_UNDECIDED
    return None, STATUS_UNKNOWN


_OTHER_DATE_LABELS = ("予約開始", "予約受付", "受注開始", "受注受付", "受注期間", "抽選",
                      "発送開始", "発送", "出荷", "お届け")


def other_dates(description) -> list[str]:
    """Reservation/order/shipping date phrases kept apart from 発売日."""
    found = []
    for part in re.split(r"<br\s*/?>|\n|。", str(description or ""), flags=re.I):
        sentence = _clean(part)
        if _DATE.search(sentence) and any(label in sentence for label in _OTHER_DATE_LABELS):
            found.append(sentence[:120])
    return found


_BRACKETED = re.compile(r"[「『]([^」』]+)[」』]")
# Brand word (and the series word right after it) that every official title
# may start with; it never tells two products apart.
_BRAND_PREFIX = re.compile(
    r"^(?:ポケモンカードゲーム|ポケットモンスターカードゲーム)\s*"
    r"(?:(?:MEGA|スカーレット\s*&\s*バイオレット|ソード\s*&\s*シールド|サン\s*&\s*ムーン|"
    r"XY\s*BREAK|XY|BW|DPt|DP|LEGEND|ADV|PCG)(?=[\s「『]|$))?\s*")


def short_name(official_name: str, category: str | None = CATEGORY_BOX,
               genre: str | None = None) -> str | None:
    """Short product name, taken only from words of the official title.

    BOX (booster): the quoted product name (拡張パック「ハドウシーカー」 ->
    ハドウシーカー; 拡張パックデラックス「X」 -> XDX, the form the master and
    stores use).  None when the title has no or several quoted parts: the
    short name is then not published and is not guessed.
    Sets and everything else: the whole title without the brand/series
    prefix and without the quote marks, so the form word stays
    (スターターデッキ&ビルドセット「古代のコライドンex」 ->
    スターターデッキ&ビルドセット 古代のコライドンex)."""
    name = _clean(official_name)
    if category == CATEGORY_BOX:
        parts = _BRACKETED.findall(name)
        if len(parts) != 1 or not parts[0].strip():
            return None
        short = parts[0].strip()
        if (genre or title_genre(name)) == "拡張パックデラックス":
            short += "DX"
        return short
    value = _BRAND_PREFIX.sub("", name)
    value = re.sub(r"[「」『』]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


_SERIES_PATH = (
    re.compile(r"^/ex/([a-z]{1,4}\d{1,2}[a-z]?)/?$"),
    re.compile(r"^/products/[a-z]+/([a-z]{1,4}\d{1,2}[a-z]?)\.html$"),
)


def series_slug(detail_url: str | None) -> str | None:
    """Series-code-like slug of an official detail page path (/ex/sv9/ -> SV9).

    Only a candidate: one page can cover several products (/ex/sv11/ holds
    ブラックボルト and ホワイトフレア), see ``assign_series_codes``."""
    if not detail_url:
        return None
    parsed = urlparse(detail_url)
    if parsed.netloc and parsed.netloc != "www.pokemon-card.com":
        return None
    for pattern in _SERIES_PATH:
        match = pattern.match(parsed.path.lower())
        if match:
            return match.group(1).upper()
    return None


def pokemon_center_url(url: str | None) -> str | None:
    """Pokémon Center Online link without tracking parameters."""
    if not url:
        return None
    parsed = urlparse(url)
    if "pokemoncenter-online.com" not in parsed.netloc:
        return None
    code = parse_qs(parsed.query).get("p_cd")
    if code:
        return f"https://www.pokemoncenter-online.com/?p_cd={code[0]}"
    return f"https://www.pokemoncenter-online.com{parsed.path}"


def _absolute(url: str | None) -> str | None:
    url = (url or "").strip()
    return urljoin(BASE_URL + "/", url) if url else None


def official_url(item: dict) -> str:
    """Detail page when the site links one, else the keyword search URL."""
    detail = _absolute(item.get("link_detailPage"))
    if detail:
        return detail
    keyword = _clean(item.get("productTitle"))
    return SEARCH_PAGE + "?" + urlencode({"keyword": keyword})


# ----------------------------------------------------------- classification

# Title words that make a product something other than a sealed BOX/set.
_EXCLUDE_RULES = (
    (re.compile(r"カートン"), "カートン"),
    (re.compile(r"psa|鑑定", re.I), "鑑定品"),
    (re.compile(r"海外|英語版|english|中国語|韓国語|繁体|簡体", re.I), "海外版"),
    (re.compile(r"スリーブ|デッキシールド|デッキケース|プレイマット|ラバーマット|ダメカン|"
                r"コイン(?!.*セット)|マーカー|カードボックス|ローダー|ストレージ|"
                r"コレクションファイル|リフィル|ディスプレイフレーム|キャリングケース|"
                r"ポーチ|フィギュア|ぬいぐるみ"), "サプライ・グッズ"),
    (re.compile(r"(?:^|\s)プロモ(?:カード)?(?:パック)?(?:\s|$)|プロモカードパック"), "プロモカード"),
    (re.compile(r"ジャンボカード(?!.*(?:セット|box|ボックス))", re.I), "ジャンボカード単品"),
)

# Genre words of an expansion title (the API's productType is 拡張パック for
# all of them; the search page's ジャンル filter splits 拡張パック／強化拡張パック／
# ハイクラスパック).  Longest first.
_PACK_GENRES = ("拡張パックデラックス", "強化拡張パック", "ハイクラスパック",
                "プレミアムチャンピオンパック", "ムービースペシャルパック", "コンセプトパック",
                "基本拡張パック", "ジム拡張", "強化パック", "拡張パック")
_STANDARD_GENRES = ("拡張パックデラックス", "強化拡張パック", "ハイクラスパック", "拡張パック",
                    "基本拡張パック", "ジム拡張", "強化パック")
# Expansion-type titles that are not booster products (sold as sets).
_EXPANSION_SET_WORDS = re.compile(r"セット|box|ボックス|デッキ", re.I)

_SET_WORDS = re.compile(
    r"スペシャルbox|スペシャルセット|スターターセット|スタートデッキ|デッキビルドbox|"
    r"プレミアムトレーナーボックス|トレーナーボックス|コレクターボックス|コレクションボックス|"
    r"ポケモンセンターセット|ジムセット|カードファイルセット|カードセット|デッキセット|"
    r"構築デッキ|記念デッキ|ハイクラスデッキ|バトルアカデミー|ファミリーポケモンカードゲーム|"
    r"アタッシュケースセット|box|ボックス|セット|デッキ", re.I)
# Deck products of the 構築デッキ type whose titles carry no set word.
_DECK_WORDS = re.compile(r"スターターパック|スターター|エントリーパック|イントロパック|"
                         r"ポケモンジム第|クイックスターター")
# その他の商品 without a set word: single packs, sheets and files.
_SINGLE_ITEM_RULES = (
    (re.compile(r"パック"), "単品パック"),
    (re.compile(r"シート|ファイル"), "シート・ファイル"),
    (re.compile(r"コレクション"), "単品パック"),
)


def title_genre(official_name: str) -> str | None:
    head = _clean(official_name)
    for genre in _PACK_GENRES:
        if genre in head:
            return genre
    return None


def classify(official_name: str, raw_label: str, api_type: str | None = None) -> dict:
    """Map an official product to "box" / "pokemon_sets" / None (対象外).

    Returns {"category", "product_type", "exclude_reason", "ambiguity"}.
    BOX = a booster product of the 拡張パック type (its BOX is compared);
    ポケカセット = deck products, special sets/BOXes, limited boxes;
    everything else is excluded with a reason."""
    name = _clean(official_name)
    folded = name.casefold()
    label = _clean(raw_label)
    out = {"category": CATEGORY_EXCLUDED, "product_type": None,
           "exclude_reason": None, "ambiguity": None}
    for pattern, reason in _EXCLUDE_RULES:
        if pattern.search(folded):
            out["exclude_reason"] = reason
            return out
    if label == "周辺グッズ" or api_type == "peripheral":
        out["exclude_reason"] = "周辺グッズ（サプライ）"
        return out
    if label == "拡張パック" or api_type == "expansion":
        genre = title_genre(name)
        if _EXPANSION_SET_WORDS.search(folded) and genre is None:
            out.update(category=CATEGORY_SET, product_type="セット（拡張パック種別）",
                       ambiguity="拡張パック種別だがセット・BOXの語を含む")
            return out
        out.update(category=CATEGORY_BOX, product_type=genre or "拡張パック（ジャンル表記なし）")
        if genre is None:
            out["ambiguity"] = "拡張パック種別だが名前にパックのジャンルがない"
        elif genre not in _STANDARD_GENRES:
            out["ambiguity"] = f"特殊なパック（{genre}）：BOXで売られたかは公式に記載なし"
        return out
    if label == "構築デッキ" or api_type == "construction":
        match = _SET_WORDS.search(folded) or _DECK_WORDS.search(folded)
        out.update(category=CATEGORY_SET, product_type=match.group(0) if match else "構築デッキ")
        return out
    if label == "その他の商品" or api_type == "others":
        match = _SET_WORDS.search(folded)
        if match:
            out.update(category=CATEGORY_SET, product_type=match.group(0))
            return out
        for pattern, reason in _SINGLE_ITEM_RULES:
            if pattern.search(folded):
                out["exclude_reason"] = reason
                return out
        out.update(exclude_reason="セット・BOX・デッキの語がない",
                   ambiguity="種類を名前から判別できない（要確認）")
        return out
    out["exclude_reason"] = f"未知の商品の種類（{label or '空'}）"
    return out


def official_key(record: dict) -> str:
    """Stable identity of an official listing across runs."""
    return normalize_name(record.get("official_name") or "") + "|" + (record.get("release_date") or "")


def parse_product(item: dict, *, checked_at: str, api_type: str | None = None) -> dict:
    name = _clean(item.get("productTitle"))
    label = _clean(item.get("productType"))
    release_date, status = parse_release_date(item.get("releaseDate"))
    detail = _absolute(item.get("link_detailPage"))
    card_list = _absolute(item.get("link_cardList"))
    record = {
        "official_name": name or None,
        "short_name": None,  # set below (depends on the category)
        "game": "pokemon",
        "product_type": None,
        "series_code": None,  # set by assign_series_codes (needs the whole list)
        "series_slug": series_slug(detail),
        "release_date": release_date,
        "release_date_status": status,
        "release_date_text": _clean(item.get("releaseDate")) or None,
        "other_dates": other_dates(item.get("description")),
        "jan_code": None,  # the product DB publishes no JAN
        "official_url": official_url(item),
        "detail_page_url": detail,
        "card_list_url": card_list,
        "pokemon_center_url": pokemon_center_url(item.get("link_pokemonCenter")),
        "first_seen": checked_at,
        "last_checked": checked_at,
        "raw_category_label": label or None,
        "api_product_type": api_type,
        "title_genre": title_genre(name),
    }
    record.update(classify(name, label, api_type))
    record["category_label"] = CATEGORY_LABELS[record["category"]]
    record["short_name"] = (short_name(name, record["category"], record["title_genre"])
                            if name else None)
    record["official_key"] = official_key(record)
    return record


def _code_style(slug: str) -> str:
    """SV9A -> SV9a (the official code style: capital series, small suffix)."""
    match = re.fullmatch(r"([A-Z]+)(\d+)([A-Z]?)", slug)
    return f"{match.group(1)}{match.group(2)}{match.group(3).lower()}" if match else slug


def assign_series_codes(records: list[dict]) -> list[dict]:
    """series_code = detail-page slug when that page belongs to one booster.

    The code comes from the official detail page path (/ex/sv9a/ -> SV9a).
    A page shared by several boosters (/ex/sv11/ = ブラックボルト,
    ホワイトフレア and both DX) names a series, not a product, so those keep
    None.  Sets never get a code (their page is the booster's page)."""
    counts: dict[str, int] = {}
    for record in records:
        slug = record.get("series_slug")
        if slug and record.get("category") == CATEGORY_BOX:
            counts[slug] = counts.get(slug, 0) + 1
    for record in records:
        slug = record.get("series_slug")
        record["series_code"] = (_code_style(slug) if slug and record.get("category") == CATEGORY_BOX
                                 and counts.get(slug) == 1 else None)
    return records


def merge_history(previous: Iterable[dict], current: Iterable[dict]) -> list[dict]:
    """Keep first_seen from an earlier run; idempotent for the same input."""
    seen = {}
    for record in previous or ():
        key = record.get("official_key") or official_key(record)
        if record.get("first_seen"):
            old = seen.get(key)
            seen[key] = min(old, record["first_seen"]) if old else record["first_seen"]
    merged = []
    for record in current:
        out = dict(record)
        key = out.get("official_key") or official_key(out)
        if key in seen:
            out["first_seen"] = min(seen[key], out.get("first_seen") or seen[key])
        merged.append(out)
    return merged


# ---------------------------------------------------------- new detection

MASTER_COLUMNS = {
    "name": "商品名", "aliases": "別名・表記揺れ", "normalized": "正規化名",
    "official_name": "公式正式名称", "source_url": "発売日出典URL",
    "game": "ゲーム種別（内部）", "kind": "商品区分（内部）", "product_id": "商品ID",
    "series_code": "型番", "release_date": "発売日",
}
_MASTER_KIND = {CATEGORY_BOX: "box", CATEGORY_SET: "special_set"}

# Leading brand/series words of official set titles; the rest of the title
# (セット, BOX, ポケモンセンター...) is kept so different sets never meet.
_SET_PREFIX = re.compile(
    r"^(?:ポケモンカードゲーム\s*)?(?:mega|スカーレット\s*[&＆]\s*バイオレット|"
    r"ソード\s*[&＆]\s*シールド|サン\s*[&＆]\s*ムーン|xy\s*break|xy|bw)?\s*")


def set_key(name: str) -> str:
    """Strict key for sets: brand/series prefix, quotes and spaces removed."""
    value = normalize_name(name)
    value = _SET_PREFIX.sub("", value)
    value = re.sub(r"[\s「」『』\"'・･]+", "", value)
    return value


def _url_key(url: str) -> str | None:
    """Comparable form of an official detail URL; None for search/tracking URLs."""
    parsed = urlparse(url.strip())
    if not parsed.netloc or parsed.query:
        return None
    path = parsed.path.rstrip("/") or "/"
    if path.endswith("/index.html"):
        path = path[: -len("/index.html")] or "/"
    if path in ("/", "/products"):
        return None
    return parsed.netloc.lower().removeprefix("www.") + path.lower()


def _master_date(value) -> str | None:
    """Master 発売日 as YYYY-MM-DD (text 2025/06/06 or a Sheets serial)."""
    if value is None or value == "":
        return None
    if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
        try:
            from .release_dates import serial_to_iso_date
            return serial_to_iso_date(int(value))
        except ValueError:
            return None
    match = re.fullmatch(r"\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s*", str(value))
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return None


def _master_index(master_rows: Iterable[dict]) -> dict:
    index = {"exact": {}, "loose": {}, "set": {}, "url": {}, "series": {}, "date": {}}
    for row in master_rows:
        if (row.get(MASTER_COLUMNS["game"]) or "pokemon") != "pokemon":
            continue
        label = (row.get(MASTER_COLUMNS["name"]) or "").strip()
        if not label:
            continue
        hit = (label, (row.get(MASTER_COLUMNS["kind"]) or "").strip())
        names = [label, row.get(MASTER_COLUMNS["normalized"]) or "",
                 row.get(MASTER_COLUMNS["official_name"]) or ""]
        names += re.split(r"[\n／]", row.get(MASTER_COLUMNS["aliases"]) or "")
        for name in names:
            if not name.strip():
                continue
            index["exact"].setdefault(normalize_name(name), set()).add(hit)
            index["set"].setdefault(set_key(name), set()).add(hit)
            key = loose_match_key(name)
            if key:
                index["loose"].setdefault(key, set()).add(hit)
        for url in re.split(r"\s*;\s*|\s+", row.get(MASTER_COLUMNS["source_url"]) or ""):
            key = _url_key(url) if url else None
            if key:
                index["url"].setdefault(key, set()).add(hit)
        released = _master_date(row.get(MASTER_COLUMNS["release_date"]))
        if released:
            compact = {re.sub(r"\s+", "", normalize_name(n)) for n in names if n.strip()}
            index["date"].setdefault(released, []).append((hit, compact))
        code = (row.get(MASTER_COLUMNS["series_code"]) or "").strip().upper()
        if code:
            index["series"].setdefault(code, set()).add(hit)
    return index


def _name_hits(record: dict, index: dict) -> tuple[set, str | None]:
    """Master products named like the record (strongest rule that hits)."""
    official = record.get("official_name") or ""
    if record.get("category") == CATEGORY_BOX:
        names = [official]
        short = record.get("short_name")
        if short:
            names.append(short)  # already ends in DX for 拡張パックデラックス
        for name in names:
            hits = index["exact"].get(normalize_name(name))
            if hits:
                return set(hits), "名前（完全一致）"
        for name in names:
            key = loose_match_key(name)
            if key and key in index["loose"]:
                return set(index["loose"][key]), "名前（表記ゆれ）"
        # Generic titles (第1弾拡張パック exists in several series): the master
        # name must contain the official title and share its release date.
        compact = re.sub(r"\s+", "", normalize_name(official))
        if compact and record.get("release_date"):
            hits = {hit for hit, names_ in index["date"].get(record["release_date"], ())
                    if any(compact in name for name in names_)}
            if hits:
                return hits, "名前＋発売日"
        return set(), None
    # Sets: exact names only (store and official set names differ too much
    # for loose matching; see docs/category_expansion_2026-12-12.md §3).
    hits = index["exact"].get(normalize_name(official)) or index["set"].get(set_key(official))
    return (set(hits), "名前（完全一致）") if hits else (set(), None)


def detect_new_products(records: Iterable[dict], master_rows: Iterable[dict]) -> dict:
    """Split official BOX/set records into known / new / ambiguous / excluded.

    known: the name (BOX: official name, quoted short name, then the loose
    match key; set: exact official name) or the series code points to exactly
    one master product of the same category.
    ambiguous: several same-category products, only a product of the other
    category, or only a shared official URL match (a detail page such as
    /ex/sv11/ covers several products, so a URL alone never proves identity).
    new: nothing in the master matches.
    Pure function: the same input always gives the same output."""
    records = list(records)
    index = _master_index(master_rows)
    url_counts: dict[str, int] = {}
    for record in records:
        key = _url_key(record.get("official_url") or "")
        if key:
            url_counts[key] = url_counts.get(key, 0) + 1
    out = {"known": [], "new": [], "ambiguous": [], "excluded": []}
    for record in sorted(records, key=lambda r: (r.get("release_date") or "9999",
                                                 r.get("official_name") or "",
                                                 r.get("official_url") or "")):
        if record.get("category") == CATEGORY_EXCLUDED:
            out["excluded"].append(dict(record))
            continue
        want = _MASTER_KIND.get(record.get("category"))
        hits, how = _name_hits(record, index)
        code = record.get("series_code")
        if not hits and code and code in index["series"]:
            hits, how = set(index["series"][code]), "型番"
        url_hits = set()
        url_key = _url_key(record.get("official_url") or "")
        if url_key:
            url_hits = index["url"].get(url_key, set())
        same = sorted(label for label, kind in hits if kind == want)
        entry = {**record, "matched_master": sorted(label for label, _ in hits),
                 "match_by": how, "url_matched_master": sorted(l for l, _ in url_hits)}
        notes = [entry["ambiguity"]] if entry.get("ambiguity") else []
        if len(same) == 1:
            entry["matched_master"] = same
            out["known"].append(entry)
            continue
        if len(same) > 1:
            notes.append("マスタの複数商品に一致")
        elif hits:
            notes.append("マスタの別カテゴリの商品に一致")
        elif url_hits and url_counts.get(url_key, 0) == 1 and len(url_hits) == 1:
            notes.append("公式URLだけがマスタと一致（名前は不一致）")
            entry["match_by"] = "公式URL"
        else:
            if url_hits:  # a page shared by several products proves nothing
                entry["note"] = "公式URLは複数商品の共通ページ（マスタの " + "、".join(
                    entry["url_matched_master"]) + " と同じページ）"
            out["new"].append(entry)
            continue
        entry["ambiguity"] = "；".join(notes)
        out["ambiguous"].append(entry)
    return out


def summarize(detection: dict) -> dict:
    """Counts for logs/reports."""
    counts = {key: len(value) for key, value in detection.items()}
    for key in ("known", "new", "ambiguous"):
        for record in detection.get(key, ()):
            name = f"{key}_{record.get('category')}"
            counts[name] = counts.get(name, 0) + 1
    return counts


def master_rows_from_grid(grid: list[list]) -> list[dict]:
    """Rows of the 商品マスタ grid (header row first) as dicts."""
    if not grid:
        return []
    header = [str(cell) for cell in grid[0]]
    return [dict(zip(header, [str(c) for c in row] + [""] * (len(header) - len(row))))
            for row in grid[1:]]


# ------------------------------------------------------ registration policy
#
# Which official products may enter 商品マスタ, decided WITHOUT stored state
# (no previous run, no extra sheet), so the first full fetch is never "all
# new".  Only the release date, the run date (JST) and the master decide:
#
#   upcoming  release_date >= run date, or 発売日 未定 (no year before the
#             run year in its text)                -> 1. auto_register
#   recent    run date - RECENT_DAYS <= release_date < run date
#             -> 1. auto_register when master_registry.recent_auto_problem
#                finds nothing (confirmed date, <= RECENT_AUTO_DAYS ago,
#                certain match, series code whose prefix a known record
#                has, no similar official record); otherwise 2. review
#   past      release_date < run date - RECENT_DAYS
#             with a store listing of exactly that name -> 3. store_listed
#             without                              -> 4. official_only
#   unknown   no usable date (不明)                -> review
#   out of scope (category None)                   -> 5. out_of_scope
#   already in the master                          -> known
#
# auto_register additionally needs a certain match result ("new", no
# ambiguity) and a short name; otherwise it becomes review.  An ambiguous
# match of a past product with no store listing stays official_only, so the
# back catalogue never floods the review list.  A product announced and
# released before any run saw it lands in recent: auto only under the
# recent rule above, else review.  A passed 予定 date is never confirmed.
# store_listed is only a candidate: master_registry.plan does the certain
# store match and the write.

RECENT_DAYS = 120  # same window as master_registry.RECENT_DAYS
# Guards (same as official_onepiece): an incomplete fetch, or more than
# MAX_AUTO_PER_RUN auto candidates in one run (first fetch, a changed page or
# a changed date field), turns every auto_register into review.
MAX_AUTO_PER_RUN = 5
INCOMPLETE_FETCH_REASON = "公式一覧の取得が不完全なため自動登録しない"

PHASE_UPCOMING = "upcoming"
PHASE_RECENT = "recent"
PHASE_PAST = "past"
PHASE_UNKNOWN = "unknown"

ACTION_KNOWN = "known"
ACTION_AUTO = "auto_register"
ACTION_REVIEW = "review"
ACTION_STORE = "store_listed"
ACTION_OFFICIAL_ONLY = "official_only"
ACTION_OUT = "out_of_scope"
ACTIONS = (ACTION_AUTO, ACTION_REVIEW, ACTION_STORE, ACTION_OFFICIAL_ONLY, ACTION_KNOWN,
           ACTION_OUT)


def run_date(now: datetime | None = None) -> date:
    """The run date in JST (the cut-off is counted in Japanese calendar days)."""
    now = now or datetime.now(JST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    return now.astimezone(JST).date()


def release_phase(record: dict, today: date, recent_days: int = RECENT_DAYS) -> str:
    released = record.get("release_date")
    if released:
        try:
            day = date.fromisoformat(released)
        except ValueError:
            return PHASE_UNKNOWN
        if day >= today:
            return PHASE_UPCOMING
        if day >= today - timedelta(days=recent_days):
            return PHASE_RECENT
        return PHASE_PAST
    if record.get("release_date_status") == STATUS_UNDECIDED:
        latest = _latest_planned_day(record.get("release_date_text") or "")
        if latest is None:  # no year at all (発売日未定): not released yet
            return PHASE_UPCOMING
        if latest >= today:
            return PHASE_UPCOMING
        # A planned date (予定/上旬/…) that has already passed is judged by
        # that date like a confirmed one: recent or past, never auto.
        if latest >= today - timedelta(days=recent_days):
            return PHASE_RECENT
        return PHASE_PAST
    return PHASE_UNKNOWN


def _latest_planned_day(text: str) -> date | None:
    """Latest day a planned-date text can mean (2026年3月7日発売予定 -> that
    day; 2026年3月下旬 -> 3/31; 2026年秋 -> 11/30;
    2026年冬 -> 2027/2/28; 2026年 -> 12/31), or None without a year.
    The latest day keeps a passed plan in the recent window as long as
    possible (review, not official_only)."""
    value = _clean(text)
    days = []
    for y, m, d in _DATE.findall(value):
        try:
            days.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    for y, m in re.findall(r"(\d{4})\s*年\s*(\d{1,2})\s*月(?!\s*\d{1,2}\s*日)", value):
        y, m = int(y), int(m)
        if 1 <= m <= 12:
            days.append((date(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1))
    for y, season in re.findall(r"(\d{4})\s*年(?!\s*\d{1,2}\s*月)\s*(春|夏|秋|冬)?", value):
        y = int(y)
        days.append({"春": date(y, 5, 31), "夏": date(y, 8, 31), "秋": date(y, 11, 30),
                     "冬": date(y + 1, 2, 28)}.get(season, date(y, 12, 31)))
    return max(days) if days else None


def _record_keys(record: dict) -> set:
    keys = set()
    for name in (record.get("official_name"), record.get("short_name")):
        if name:
            keys.add(set_key(name))
            if record.get("category") == CATEGORY_BOX:
                keys.add(set_key(name + "BOX"))
    keys.discard("")
    return keys


def _recent_problem(record: dict, today: date, group: str, certain: bool,
                    known_prefixes: set, detection: dict, fetch_complete: bool) -> str:
    """master_registry.recent_auto_problem for a recent Pokémon record (the
    planner checks the same rule again against 商品マスタ)."""
    try:
        released = date.fromisoformat(record.get("release_date") or "")
    except ValueError:
        released = None
    mine_key = record.get("official_key") or official_key(record)
    keys = {k for k in (loose_match_key(n) for n in (record.get("official_name"),
                                                      record.get("short_name")) if n) if len(k) >= 3}
    code = (record.get("series_code") or "").upper()
    similar = []
    for other_group in ("known", "new", "ambiguous"):
        for other in detection.get(other_group, ()):
            if (other.get("official_key") or official_key(other)) == mine_key:
                continue
            theirs = {k for k in (loose_match_key(n) for n in (other.get("official_name"),
                                                                other.get("short_name")) if n)
                      if len(k) >= 3}
            if (code and (other.get("series_code") or "").upper() == code) or any(
                    a == b or a in b or b in a for a in keys for b in theirs):
                similar.append(other.get("short_name") or other.get("official_name") or "?")
    return recent_auto_problem(
        released=released, status=record.get("release_date_status"), today=today, code=code,
        known_prefixes=known_prefixes, certain=certain and bool(record.get("short_name")),
        fetch_complete=fetch_complete, similar=similar)


def registration_policy(detection: dict, *, today: date, listing_names: Iterable[str] = (),
                        recent_days: int = RECENT_DAYS, fetch_complete: bool = True,
                        max_auto: int = MAX_AUTO_PER_RUN) -> dict:
    """Sort a detect_new_products result into the five policy outcomes.

    ``listing_names``: product names stores list now (raw or cleaned); a
    past product counts as listed only when one listing name equals its
    official/short name (set_key, plus 「 BOX」 for boosters) and no other
    official record has that name.  Pure; same input -> same output."""
    listed = {set_key(n) for n in listing_names if isinstance(n, str) and n.strip()}
    listed.discard("")
    owners: dict[str, set] = {}
    for group in ("known", "new", "ambiguous"):
        for record in detection.get(group, ()):
            for key in _record_keys(record):
                owners.setdefault(key, set()).add(record.get("official_key") or official_key(record))
    out = {action: [] for action in ACTIONS}
    known_prefixes = {series_prefix(r.get("series_code") or "")
                      for r in detection.get("known", ())} - {""}

    def put(record: dict, phase: str | None, action: str, reason: str) -> None:
        out[action].append({**record, "release_phase": phase, "policy": action,
                            "policy_reason": reason})

    for record in detection.get("excluded", ()):
        put(record, release_phase(record, today, recent_days), ACTION_OUT,
            "対象外: " + str(record.get("exclude_reason") or "公式分類"))
    for record in detection.get("known", ()):
        put(record, release_phase(record, today, recent_days), ACTION_KNOWN, "商品マスタに登録済み")
    for group in ("new", "ambiguous"):
        for record in detection.get(group, ()):
            phase = release_phase(record, today, recent_days)
            certain = group == "new" and not record.get("ambiguity")
            if phase == PHASE_UPCOMING:
                if certain and record.get("short_name"):
                    put(record, phase, ACTION_AUTO, "発売前・発売当日の新商品")
                else:
                    put(record, phase, ACTION_REVIEW, "発売前の新商品だが要確認: " + (
                        record.get("ambiguity") or "略称がない"))
            elif phase == PHASE_RECENT:
                # First seen after its release (a failed fetch, a late run):
                # registered only under master_registry's one recent rule.
                problem = _recent_problem(record, today, group, certain, known_prefixes,
                                          detection, fetch_complete)
                if problem:
                    put(record, phase, ACTION_REVIEW, problem)
                else:
                    put(record, phase, ACTION_AUTO, f"発売後に検知した新商品（発売日 "
                        f"{record['release_date']}）。確定日・型番・既存系列・類似なし")
            elif phase == PHASE_UNKNOWN:
                put(record, phase, ACTION_REVIEW, "発売日が不明（新旧を判断できない）")
            else:
                mine = record.get("official_key") or official_key(record)
                hits = _record_keys(record) & listed
                if not hits:
                    put(record, phase, ACTION_OFFICIAL_ONLY, "過去の商品で店舗掲載なし（公式情報のみ）")
                elif certain and all(owners.get(k) == {mine} for k in hits):
                    put(record, phase, ACTION_STORE, "過去の商品で店舗掲載と名前が一致（登録候補）")
                else:
                    put(record, phase, ACTION_REVIEW, "過去の商品で店舗掲載あり、照合が不確実: " + (
                        record.get("ambiguity") or "同名の公式商品が複数"))
    guard = None
    if not fetch_complete:
        guard = INCOMPLETE_FETCH_REASON
    elif len(out[ACTION_AUTO]) > max_auto:
        guard = (f"自動登録の候補が一度に{len(out[ACTION_AUTO])}件（上限{max_auto}件）。"
                 "初回取得や公式ページの変化の可能性があるため確認する")
    if guard:
        out[ACTION_REVIEW] += [dict(r, policy=ACTION_REVIEW, policy_reason=guard)
                               for r in out[ACTION_AUTO]]
        out[ACTION_AUTO] = []
    for action in ACTIONS:
        out[action].sort(key=lambda r: (r.get("release_date") or "9999", r.get("official_name") or "",
                                        r.get("official_url") or ""))
    return out


def policy_counts(policy: dict) -> dict:
    counts = {action: len(policy.get(action, ())) for action in ACTIONS}
    for action in ACTIONS:
        for record in policy.get(action, ()):
            key = f"{action}_{record.get('category')}"
            counts[key] = counts.get(key, 0) + 1
    return counts


# --------------------------------------------------------------------- CLI


def run_check(master_rows: list[dict], *, previous: list[dict] | None = None,
              today: date | None = None, listing_names: Iterable[str] = (),
              recent_days: int = RECENT_DAYS, mode: str = "full", **fetch_kwargs) -> dict:
    """Fetch, keep first_seen from ``previous``, detect new products and
    apply the registration policy.  Never raises.

    mode "daily": only the last ``recent_days`` (fetch_recent, ~3 requests);
    mode "full": the whole catalogue (~34 requests, for an occasional
    reconciliation, e.g. weekly).  The policy is the same for both."""
    today = today or run_date(fetch_kwargs.get("now"))
    if mode == "daily":
        fetched = fetch_recent(today, days=recent_days, **fetch_kwargs)
    else:
        fetched = fetch_official_products(**fetch_kwargs)
    empty = {"known": [], "new": [], "ambiguous": [], "excluded": []}
    try:
        records = merge_history(previous or [], fetched["records"])
        detection = detect_new_products(records, master_rows)
        policy = registration_policy(detection, today=today, listing_names=listing_names,
                                     recent_days=recent_days,
                                     fetch_complete=fetched["status"] == "ok")
    except Exception as exc:  # detection must not break the caller either
        fetched["errors"].append({"product_type": None, "page": None,
                                  "message": f"照合に失敗: {type(exc).__name__}: {exc}"})
        fetched["status"] = "error"
        records, detection = fetched["records"], empty
        policy = {action: [] for action in ACTIONS}
    return {"status": fetched["status"], "checked_at": fetched["checked_at"],
            "mode": mode, "date_lower": fetched.get("date_lower"),
            "run_date": today.isoformat(), "recent_days": recent_days,
            "requests": fetched["requests"], "hit_counts": fetched["hit_counts"],
            "errors": fetched["errors"], "records": records, "detection": detection,
            "summary": summarize(detection), "policy": policy,
            "policy_summary": policy_counts(policy)}


def listing_names_from_collected(data: dict) -> list[str]:
    """Pokémon listing names (raw and cleaned) of a saved collected.json."""
    names = []
    for store in (data.get("stores") or {}).values():
        for listing in store.get("listings") or ():
            if "ワンピ" in str(listing.get("category") or ""):
                continue
            for key in ("raw_name", "product_name"):
                if listing.get(key):
                    names.append(str(listing[key]))
    return names


def main(argv=None) -> int:
    import argparse
    import csv

    parser = argparse.ArgumentParser(description="ポケカ公式の商品一覧を読み、マスタにない商品を一覧にする（読み取りのみ）")
    parser.add_argument("--master-csv", action="append", default=[],
                        help="商品マスタのCSV（見出し付き、複数可）")
    parser.add_argument("--master-grid-json", help="商品マスタの値（見出し行を含む2次元配列のJSON）")
    parser.add_argument("--previous", help="前回の出力JSON（first_seen を引き継ぐ）")
    parser.add_argument("--raw-dir", help="取得したページを保存するフォルダ")
    parser.add_argument("--out", required=True, help="結果JSONの保存先")
    parser.add_argument("--mode", choices=("daily", "full"), default="full",
                        help="daily＝直近の発売分だけ（約3回のアクセス）、full＝全件（照合用、約34回）")
    parser.add_argument("--from-raw", help="保存済みのページから読み直す（公式サイトにアクセスしない）")
    parser.add_argument("--today", help="実行日（YYYY-MM-DD、省略時は今日・日本時間）")
    parser.add_argument("--listings", action="append", default=[],
                        help="店舗の取得結果 collected.json（過去商品の店舗掲載の確認用、複数可）")
    args = parser.parse_args(argv)
    rows: list[dict] = []
    if args.master_grid_json:
        rows += master_rows_from_grid(json.loads(Path(args.master_grid_json).read_text("utf-8")))
    for path in args.master_csv:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            rows += list(csv.DictReader(handle))
    previous = []
    if args.previous and Path(args.previous).exists():
        previous = json.loads(Path(args.previous).read_text("utf-8")).get("records", [])
    names: list[str] = []
    for path in args.listings:
        names += listing_names_from_collected(json.loads(Path(path).read_text("utf-8")))
    today = date.fromisoformat(args.today) if args.today else None
    fetch_kwargs = {"raw_dir": args.raw_dir}
    if args.from_raw:
        fetch_kwargs = {"opener": raw_dir_opener(args.from_raw), "sleep": lambda _s: None}
    result = run_check(rows, previous=previous, today=today, listing_names=names,
                       mode=args.mode, **fetch_kwargs)
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
    summary = result["summary"]
    print(f"状態: {result['status']}  リクエスト: {result['requests']}  "
          f"掲載: {result['hit_counts']}  既知: {summary.get('known', 0)}  "
          f"新規候補: {summary.get('new', 0)}  要確認: {summary.get('ambiguous', 0)}  "
          f"対象外: {summary.get('excluded', 0)}")
    counts = result["policy_summary"]
    print(f"実行日: {result['run_date']}  自動登録: {counts[ACTION_AUTO]}  "
          f"要確認: {counts[ACTION_REVIEW]}  店舗掲載あり(過去): {counts[ACTION_STORE]}  "
          f"公式情報のみ: {counts[ACTION_OFFICIAL_ONLY]}  登録済み: {counts[ACTION_KNOWN]}  "
          f"対象外: {counts[ACTION_OUT]}")
    for error in result["errors"]:
        print(f"取得エラー: {error}")
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
