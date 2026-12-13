"""Official ONE PIECE CARD GAME product info (www.onepiece-cardgame.com).

Read-only helper that lists products from the official Japanese product
index (``/products/?subcategory=...&page=N``), turns each list entry into a
record with the shared official-product schema, decides whether it belongs
to the ワンピBOX category, and compares the records with the product master
to find new candidates.

Access notes (checked 2026-12-13): the site has no robots.txt (404) and no
terms page beyond the footer notice that forbids unauthorised reuse
(転用・転載) of its images, text and data.  We only read factual metadata
(name, series code, release date) for internal matching; nothing from the
site is republished.  The product index is server-rendered HTML; the site
uses no JSON API for it.  Fetching is gentle: one list page at a time,
``delay`` seconds (>= 2) between requests, generic User-Agent.

Rules:
- Unpublished values stay ``None``; nothing is guessed.
- ``release_date`` is only the 発売日 the site states with a full date.
  予約/受注/発送 dates go to ``other_dates`` and never become release_date.
- Fetch errors come back as ``{"ok": False, "error": ...}``; the fetcher
  never raises into the price pipeline.
"""

from __future__ import annotations

import html as html_lib
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .master_registry import recent_auto_problem
from .normalize import loose_match_key, normalize_name
from .sheet_schema import MASTER_COLUMNS

BASE_URL = "https://www.onepiece-cardgame.com"
LIST_URL = BASE_URL + "/products/?subcategory={subcategory}&page={page}"
USER_AGENT = "Mozilla/5.0 (compatible; product-info-check)"
SUBCATEGORIES = ("all", "boosters", "decks", "others")
MIN_DELAY = 2.0
JST = timezone(timedelta(hours=9))

# Shared schema (agent D uses the same field names for Pokémon).
RECORD_FIELDS = (
    "official_name", "short_name", "game", "product_type", "category", "series_code",
    "release_date", "release_date_status", "jan_code", "official_url",
    "first_seen", "last_checked", "raw_category_label",
)
# Extra fields kept alongside the shared ones.
EXTRA_FIELDS = ("release_date_raw", "other_dates", "scope", "scope_reason", "scope_basis",
                "data_cat", "official_price_raw")

# ``category`` values (agreed with master_registry): in scope -> this key,
# anything else -> None.
CATEGORY_KEY = "one_piece_box"

# Series prefixes of the booster lines registered in 商品マスタ as ワンピBOX
# before 2026-12-13 (OP・EB・PRB).  Used only to *describe* a record
# (scope_basis.known_prefix); a booster is never excluded because its prefix
# is new (e.g. PEB).  Deck prefixes listed under ブースター make the record
# ambiguous.
KNOWN_BOOSTER_PREFIXES = ("OP", "EB", "PRB")
DECK_PREFIXES = ("ST",)
# Kept for compatibility with callers of the first version.
IN_SCOPE_PREFIXES = KNOWN_BOOSTER_PREFIXES

# Name prefixes of booster products, longest first (stripped for short_name).
_TYPE_PREFIXES = ("プレミアムエクストラブースター", "エクストラブースター", "プレミアムブースター",
                  "ブースターパック")
# Form word at the start of an official booster name: 〜ブースター / 〜ブースターパック.
# The official site sells every such product as packs (「内容 1パック：カードN枚」,
# メーカー希望小売価格 per pack); stores buy them back as BOXes of packs.
_BOOSTER_WORD_RE = re.compile(r"^(\S*ブースター(?:パック)?)\s+\S")
# Words that mean a set / deck / bundle even inside the ブースター category.
_SET_WORDS = ("セット", "デッキ", "ボックス", "box", "ギフト", "バンドル", "詰め合わせ")

_CODE_RE = re.compile(r"[【\[]\s*([A-Za-z]{1,5})\s*-?\s*(\d{1,3})\s*[】\]]")
_FULL_DATE_RE = re.compile(r"(\d{4})\s*[./年-]\s*(\d{1,2})\s*[./月-]\s*(\d{1,2})")
_ITEM_RE = re.compile(r'<li class="linkListColBox"\s+data-cat="([^"]*)"\s*>(.*?)</li>', re.S)
_OTHER_DATE_LABELS = ("予約", "受注", "発送", "抽選", "出荷", "お届け")

# Words that exclude an entry from ワンピBOX even if it sits under ブースター.
_EXCLUDE_WORDS = (
    ("カートン", "カートン（BOXではない）"),
    ("psa", "PSA鑑定品"),
    ("英語版", "海外版・英語版"),
    ("english", "海外版・英語版"),
    ("1パック", "単品パック"),
)


# --------------------------------------------------------------------- parse

def _text(fragment: str | None) -> str:
    if fragment is None:
        return ""
    value = re.sub(r"<[^>]+>", " ", fragment)
    value = html_lib.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def parse_series_codes(title: str) -> list[str]:
    """All bracketed series codes in a title, normalized to ``OP-19``."""
    codes = []
    for prefix, number in _CODE_RE.findall(title or ""):
        code = f"{prefix.upper()}-{int(number):02d}"
        if code not in codes:
            codes.append(code)
    return codes


def short_name_of(official_name: str | None) -> str | None:
    """Official name without the product-type prefix (ブースターパック etc.)."""
    if not official_name:
        return None
    name = official_name.strip()
    for prefix in _TYPE_PREFIXES:
        if name.startswith(prefix):
            rest = name[len(prefix):].strip()
            return rest or None
    m = _BOOSTER_WORD_RE.match(name)
    if m:  # a booster line whose form word is new (e.g. 〜ブースター)
        return name[len(m.group(1)):].strip() or None
    return name


def booster_word(official_name: str | None) -> str | None:
    """Leading form word of a booster name (ブースターパック, エクストラブースター…)."""
    m = _BOOSTER_WORD_RE.match((official_name or "").strip())
    return m.group(1) if m else None


_TENTATIVE_RE = re.compile(r"予定|以降|順次|ごろ|頃|上旬|中旬|下旬|延期")


def parse_release(text: str | None, datetime_attr: str | None = None):
    """Return (release_date ISO or None, status, raw text).

    確定: a full date is stated as 発売日.  未定: the site says 未定 or gives only
    a month/season.  不明: nothing about the release date is shown.
    """
    raw = _text(text) if text else ""
    if raw and _TENTATIVE_RE.search(raw):
        # 「2026年12月1日発売予定」「（予定）」「以降順次」…: not a confirmed date,
        # even when a full date is written (the same rule as ポケカ公式).
        return None, "未定", raw
    if datetime_attr:
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", datetime_attr.strip())
        if m and _valid_date(*m.groups()):
            return "-".join(m.groups()), "確定", raw or datetime_attr
    if raw:
        m = _FULL_DATE_RE.search(raw)
        if m and _valid_date(*m.groups()):
            y, mo, d = m.groups()
            return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}", "確定", raw
        return None, "未定", raw
    return None, "不明", None


def _valid_date(y, m, d) -> bool:
    try:
        datetime(int(y), int(m), int(d))
        return True
    except ValueError:
        return False


def parse_list_page(page_html: str):
    """Parse one product index page -> (items, max_page or None).

    Each item: url, title, data_cat, category_label, date_text, datetime_attr,
    other_dates.  The site prints 発売日 in ``linkListColDate``.
    """
    items = []
    for data_cat, block in _ITEM_RE.findall(page_html):
        href = re.search(r'<a\s+href="([^"]*)"', block)
        title = re.search(r'class="linkListColTitle"[^>]*>(.*?)</h4>', block, re.S)
        cat = re.search(r'class="linkListColCat"[^>]*>(.*?)</span>', block, re.S)
        date_text, datetime_attr = None, None
        other_dates = {}
        for p in re.findall(r'<p class="linkListColDate"[^>]*>(.*?)</p>', block, re.S):
            head = _text((re.search(r'class="head"[^>]*>(.*?)</span>', p, re.S) or [None, ""])[1])
            if any(label in head for label in _OTHER_DATE_LABELS):
                other_dates[head] = _text(re.sub(r'<span class="head"[^>]*>.*?</span>', "", p, flags=re.S))
                continue
            if "発売" not in head:
                continue
            dt = re.search(r'<time[^>]*datetime="([^"]*)"', p)
            datetime_attr = dt.group(1) if dt else None
            date_text = _text(re.sub(r'<span class="head"[^>]*>.*?</span>', "", p, flags=re.S))
        price = re.search(r'class="linkListColPrice"[^>]*>.*?class="data"[^>]*>(.*?)</span>', block, re.S)
        url = html_lib.unescape(href.group(1)).strip() if href else ""
        if url and url.startswith("/"):
            url = BASE_URL + url
        items.append({
            "url": url or None,
            "title": _text(title.group(1)) if title else "",
            "data_cat": data_cat,
            "category_label": _text(cat.group(1)) if cat else None,
            "date_text": date_text,
            "datetime_attr": datetime_attr,
            "other_dates": other_dates,
            "price_raw": _text(price.group(1)) if price else None,
        })
    max_page = None
    m = re.search(r'class="pageMax"[^>]*>\s*(\d+)\s*<', page_html)
    if m:
        max_page = int(m.group(1))
    else:
        pages = [int(n) for n in re.findall(r'[?&](?:amp;)?page=(\d+)', page_html)]
        max_page = max(pages) if pages else None
    return items, max_page


def parse_detail_page(page_html: str) -> dict:
    """Detail page -> official_name, release_date(+status/raw), other_dates, jan_code.

    Product detail pages show a 「発売日」 heading followed by the date; old
    pages (boosters/opXX.php) and new pages (/products/opXX.html) both do.
    JAN codes are not published on the pages seen so far -> None.
    """
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page_html, flags=re.S)
    lines = [line for line in (_text(x) for x in re.split(r"<[^>]+>", body)) if line]
    official_name = None
    m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.S)
    if m:
        name = re.split(r"\s+[|｜−–-]\s+", _text(m.group(1)))[0].strip()
        official_name = name if name and "公式サイト" not in name else None
    release_raw = None
    other_dates = {}
    for i, line in enumerate(lines[:-1]):
        if line == "発売日" and release_raw is None:
            release_raw = lines[i + 1]
        elif any(label in line for label in _OTHER_DATE_LABELS) and line.endswith("日") \
                and len(line) <= 12 and _FULL_DATE_RE.search(lines[i + 1]):
            other_dates[line] = lines[i + 1]
    release_date, status, raw = parse_release(release_raw)
    contents = price = None
    for i, line in enumerate(lines[:-1]):
        if line == "内容" and contents is None:
            contents = lines[i + 1]
        elif line == "メーカー希望小売価格" and price is None:
            price = lines[i + 1]
    jan = re.search(r"JAN(?:コード)?\s*[:：]?\s*(\d{13}|\d{8})\b", " ".join(lines))
    return {"official_name": official_name, "release_date": release_date,
            "release_date_status": status, "release_date_raw": raw,
            "other_dates": other_dates, "jan_code": jan.group(1) if jan else None,
            # Form evidence, e.g. "1パック：カード6枚（全126種+1種）" and "240円(税込)".
            "contents_raw": contents, "price_raw": price,
            "sold_as_packs": bool(contents and re.match(r"1\s*パック", contents))}


# ------------------------------------------------------------------ classify

def classify_with_basis(title: str, data_cat: str | None, category_label: str | None = None):
    """Return (scope, reason, basis); scope is in_scope / excluded / ambiguous.

    Decided by the official category (``data-cat`` and its label) and the form
    evidence in the official name, never by whether the series prefix is
    already known:
    - in_scope: category ブースター + a booster form word at the start of the
      name (ブースターパック / エクストラブースター / プレミアムブースター /
      プレミアムエクストラブースター / any other 〜ブースター) + exactly one
      series code + no set/deck words.  These are pack products that stores
      buy back as BOXes of packs.
    - excluded: decks, supplies, other set products, English edition, cartons,
      graded items, single packs.
    - ambiguous (review, never auto): unknown category, category and label
      disagree, booster without a form word, no/several codes, set/deck words,
      a deck prefix listed under ブースター.
    ``basis`` records the evidence used (for ``scope_basis``)."""
    name = normalize_name(title or "")
    codes = parse_series_codes(title)
    word = booster_word(title)
    prefix = codes[0].split("-")[0] if len(codes) == 1 else None
    label = category_label or ""
    basis = {"data_cat": data_cat, "category_label": category_label, "form_word": word,
             "series_codes": codes, "series_prefix": prefix,
             "known_prefix": (prefix in KNOWN_BOOSTER_PREFIXES) if prefix else None}
    cat_text = f"公式分類={label or '表示なし'}（data-cat={data_cat or 'なし'}）"
    for w, reason in _EXCLUDE_WORDS:
        if w in name:
            return "excluded", f"{reason}／{cat_text}", basis
    if data_cat == "decks" or "デッキ" in label:
        return "excluded", f"デッキ商品（スタートデッキ等）／{cat_text}", basis
    if data_cat == "others" or label == "その他":
        if any(w in name for w in ("スリーブ", "プレイマット", "カードケース", "ストレージ",
                                   "デッキケース", "ローダー", "ファイル", "ポーチ", "ダイス",
                                   "シート", "マーカー")):
            return "excluded", f"サプライ／{cat_text}", basis
        return "excluded", f"その他の商品（セット商品等）／{cat_text}", basis
    if data_cat != "boosters" and label != "ブースター":
        return "ambiguous", f"分類が不明（data-cat={data_cat!r}, 表示={category_label!r}）", basis
    if data_cat != "boosters" or label not in ("ブースター", ""):
        return "ambiguous", f"分類と表示が食い違う（data-cat={data_cat!r}, 表示={category_label!r}）", basis
    if not word:
        return "ambiguous", f"{cat_text}だが商品名に「〜ブースター」の形態語がない（形態が不明）", basis
    if not codes:
        return "ambiguous", f"{cat_text}・形態語={word}だが型番が読めない", basis
    if len(codes) > 1:
        return "ambiguous", f"{cat_text}・型番が複数ある（{'・'.join(codes)}）", basis
    if prefix in DECK_PREFIXES:
        return "ambiguous", f"{cat_text}だが型番 {codes[0]} はデッキの型番", basis
    hits = [w for w in _SET_WORDS if w in name]
    if hits:
        return "ambiguous", f"{cat_text}だが商品名にセット等の語（{'・'.join(hits)}）がある", basis
    known = "既存の型番系列" if prefix in KNOWN_BOOSTER_PREFIXES else "新しい型番系列"
    return "in_scope", (f"{cat_text}・形態語={word}（パック商品＝BOX買取の対象）・"
                        f"型番={codes[0]}（{known} {prefix}）"), basis


def classify(title: str, data_cat: str | None, category_label: str | None = None):
    """Return (scope, reason): scope is in_scope / excluded / ambiguous."""
    scope, reason, _ = classify_with_basis(title, data_cat, category_label)
    return scope, reason


def build_record(item: dict, now: str) -> dict:
    title = item.get("title") or None
    codes = parse_series_codes(title or "")
    release_date, status, raw = parse_release(item.get("date_text"), item.get("datetime_attr"))
    scope, reason, basis = classify_with_basis(title or "", item.get("data_cat"),
                                               item.get("category_label"))
    record = {
        "official_name": title,
        "short_name": short_name_of(title),
        "game": "one_piece",
        "product_type": "box" if scope == "in_scope" else None,
        "category": CATEGORY_KEY if scope == "in_scope" else None,
        "series_code": codes[0] if len(codes) == 1 else None,
        "release_date": release_date,
        "release_date_status": status,
        "jan_code": None,
        "official_url": item.get("url"),
        "first_seen": now,
        "last_checked": now,
        "raw_category_label": item.get("category_label"),
        "release_date_raw": raw,
        "other_dates": dict(item.get("other_dates") or {}),
        "scope": scope,
        "scope_reason": reason,
        "scope_basis": basis,
        "data_cat": item.get("data_cat"),
        # Official list price is per pack (not per BOX); kept as written.
        "official_price_raw": item.get("price_raw"),
    }
    return record


def record_key(record: dict) -> str:
    """Stable identity of an official record: series code, else name + URL.

    Several products can share one detail page (e.g. チャンピオンシップセット2022
    has seven variants on one URL), so the URL alone is not an identity."""
    if record.get("series_code"):
        return "code:" + record["series_code"]
    return ("name:" + normalize_name(record.get("official_name") or "")
            + "|url:" + canonical_url(record.get("official_url")))


def merge_seen(records: list[dict], previous: list[dict] | None) -> list[dict]:
    """Carry ``first_seen`` over from an earlier result (idempotent)."""
    earlier = {record_key(r): r.get("first_seen") for r in previous or [] if r.get("first_seen")}
    out = []
    for record in records:
        record = dict(record)
        first = earlier.get(record_key(record))
        if first and (not record.get("first_seen") or first < record["first_seen"]):
            record["first_seen"] = first
        out.append(record)
    return out


# --------------------------------------------------------------------- fetch

def _now_iso() -> str:
    return datetime.now(JST).replace(microsecond=0).isoformat()


def _default_opener(url: str, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept-Language": "ja"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def fetch_official_products(subcategory: str = "boosters", *, opener=None, delay: float = 3.0,
                            max_pages: int = 30, timeout: float = 30.0, now: str | None = None,
                            raw_dir: str | Path | None = None, sleep=time.sleep,
                            previous: list[dict] | None = None) -> dict:
    """Fetch and parse the official product index.  Never raises.

    ``subcategory`` "boosters" (3 pages as of 2026-12) is enough for ワンピBOX;
    "all" also lists decks/others so exclusions can be reported.
    Returns {"ok", "error", "subcategory", "pages_fetched", "listed", "records",
    "fetched_at"}.  On any failure ok=False and records holds what was parsed
    before the failure (callers should not treat a partial list as complete).
    """
    now = now or _now_iso()
    result = {"ok": False, "error": None, "subcategory": subcategory, "pages_fetched": 0,
              "requests": 0, "listed": 0, "records": [], "fetched_at": now}
    try:
        if subcategory not in SUBCATEGORIES:
            result["error"] = f"未対応の分類: {subcategory}"
            return result
        opener = opener or _default_opener
        delay = max(float(delay), MIN_DELAY)
        raw_path = Path(raw_dir) if raw_dir else None
        if raw_path:
            raw_path.mkdir(parents=True, exist_ok=True)
        items, page, last_page = [], 1, None
        while True:
            if page > 1:
                sleep(delay)
            url = LIST_URL.format(subcategory=subcategory, page=page)
            result["requests"] += 1
            try:
                page_html = opener(url, timeout)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                result["error"] = f"取得失敗（{page}ページ目）: {type(exc).__name__}: {exc}"
                break
            if raw_path:
                (raw_path / f"products_{subcategory}_p{page}.html").write_text(page_html, encoding="utf-8")
            page_items, max_page = parse_list_page(page_html)
            result["pages_fetched"] = page
            if not page_items:
                if page == 1:
                    result["error"] = "商品一覧に商品が見つからない（ページ構造が変わった可能性）"
                break
            items.extend(page_items)
            last_page = max_page if max_page is not None else last_page
            if last_page is None or page >= last_page:
                break
            if page >= max_pages:
                result["error"] = f"ページ数が上限（{max_pages}）を超えた"
                break
            page += 1
        records, seen = [], set()
        for item in items:
            record = build_record(item, now)
            key = record_key(record)
            if key in seen:
                continue
            seen.add(key)
            records.append(record)
        result["records"] = merge_seen(records, previous)
        result["listed"] = len(records)
        result["ok"] = result["error"] is None
    except Exception as exc:  # noqa: BLE001 - never raise into the pipeline
        result["ok"] = False
        result["error"] = f"想定外のエラー: {type(exc).__name__}: {exc}"
    return result


DAILY_MAX_PAGES = 5   # boosters index is 3 pages (2026-12); stop well before "all" (16)


def daily_check(master_rows: list[dict], *, opener=None, delay: float = 3.0,
                now: str | None = None, sleep=time.sleep,
                previous: list[dict] | None = None, raw_dir: str | Path | None = None) -> dict:
    """Cheap daily check: the ブースター index only (about 3 requests, no detail
    pages), then new-product detection with the past-vs-new policy.  Never
    raises.  Returns {"ok", "error", "requests", "fetch", "detection",
    "summary"}; a failed or partial fetch still returns, with every auto
    candidate turned into review."""
    fetched = fetch_official_products("boosters", opener=opener, delay=delay,
                                      max_pages=DAILY_MAX_PAGES, now=now, sleep=sleep,
                                      previous=previous, raw_dir=raw_dir)
    try:
        detection = detect_new_products(fetched["records"], master_rows,
                                        run_date=run_date_of(fetched["fetched_at"]),
                                        fetch_ok=bool(fetched["ok"]))
    except Exception as exc:  # noqa: BLE001 - never raise into the pipeline
        detection = {"new": [], "known": [], "ambiguous": [], "excluded": []}
        fetched = dict(fetched, ok=False,
                       error=f"照合で想定外のエラー: {type(exc).__name__}: {exc}")
    return {"ok": fetched["ok"], "error": fetched["error"], "requests": fetched.get("requests", 0),
            "fetch": fetched, "detection": detection, "summary": summarize(fetched, detection)}


# ------------------------------------------------------------ new detection

def canonical_url(url: str | None) -> str:
    if not url:
        return ""
    value = url.strip().lower()
    value = re.sub(r"^https?://", "", value)
    value = re.sub(r"^www\.", "", value)
    value = value.split("#")[0].split("?")[0]
    value = re.sub(r"/index\.(php|html?)$", "/", value)
    return value.rstrip("/")


def url_slug(url: str | None) -> str:
    """Product slug of an official URL: /products/op16.html, /products/boosters/op16.php
    and /products/boosters/op16/ all give "op16"."""
    path = canonical_url(url)
    if "onepiece-cardgame.com/products/" not in path:
        return ""
    last = path.rsplit("/", 1)[-1]
    return re.sub(r"\.(php|html?)$", "", last)


_LABEL_TO_KEY = {label: key for key, label in MASTER_COLUMNS.items()}


def _master_view(row: dict) -> dict:
    """Accept master rows keyed by sheet labels (商品名...) or by internal keys."""
    view = {}
    for k, v in row.items():
        key = _LABEL_TO_KEY.get(k, k)
        if k == "型番":
            key = "series_code"
        view[key] = (v or "").strip() if isinstance(v, str) else v
    return view


def _master_codes(view: dict) -> set[str]:
    codes = set()
    if view.get("series_code"):
        codes.update(parse_series_codes(f"【{view['series_code']}】"))
    if view.get("game_type") == "one_piece" and view.get("normalized_name"):
        codes.update(parse_series_codes(f"【{view['normalized_name']}】"))
    for field in ("display_name", "official_name"):
        codes.update(parse_series_codes(view.get(field) or ""))
    return codes


def _master_names(view: dict) -> set[str]:
    names = set()
    for field in ("display_name", "official_name"):
        if view.get(field):
            names.add(view[field])
    for alias in re.split(r"[\n\r]+", view.get("aliases") or ""):
        if alias.strip():
            names.add(alias.strip())
    return names


# ------------------------------------------------------- past vs. new policy
#
# Stateless: decided from the release date, the run date and 商品マスタ only,
# so the first full fetch never turns the back catalogue into "new" products.
#   upcoming : release_date >= run date (JST)          -> auto
#              (review instead when 商品マスタ has no product of that series
#               prefix yet: the first product of a new line is checked once)
#   recent   : run date - RECENT_DAYS <= release_date < run date
#              -> auto when master_registry.recent_auto_problem finds nothing
#                 (confirmed date, <= RECENT_AUTO_DAYS ago, series code with a
#                 prefix already in 商品マスタ, no similar official record),
#                 else review
#   past     : release_date < run date - RECENT_DAYS   -> store_only
#              (registered only when a store lists it; master_registry does that)
#   undated  : 発売日 未定/不明                          -> review
# Guards: a partial/failed fetch or more than MAX_AUTO_PER_RUN auto candidates
# in one run turns every auto into review.  Known/excluded records: none.
RECENT_DAYS = 120          # same window length as master_registry.RECENT_DAYS
MAX_AUTO_PER_RUN = 5


def run_date_of(now: str | None = None) -> date:
    """JST calendar date of an ISO timestamp (default: now)."""
    if now:
        try:
            value = datetime.fromisoformat(now)
            if value.tzinfo is None:
                value = value.replace(tzinfo=JST)
            return value.astimezone(JST).date()
        except ValueError:
            pass
    return datetime.now(JST).date()


def release_window(release_date: str | None, run_date: date) -> str:
    """upcoming / recent / past / undated (see the policy above)."""
    try:
        released = date.fromisoformat(release_date) if release_date else None
    except ValueError:
        released = None
    if released is None:
        return "undated"
    if released >= run_date:
        return "upcoming"
    if (run_date - released).days <= RECENT_DAYS:
        return "recent"
    return "past"


def _similar(entry: dict, entries: list[dict]) -> list[str]:
    """Other official records (not excluded) with the same series code or a
    name equal to / containing / contained in this one."""
    record = entry["record"]
    code = record.get("series_code")
    keys = {k for k in (loose_match_key(n) for n in (record.get("official_name"),
                                                      record.get("short_name")) if n) if len(k) >= 3}
    found = []
    for other in entries:
        if other is entry:
            continue
        theirs = other["record"]
        names = {k for k in (loose_match_key(n) for n in (theirs.get("official_name"),
                                                          theirs.get("short_name")) if n)
                 if len(k) >= 3}
        if (code and theirs.get("series_code") == code) or any(
                a == b or a in b or b in a for a in keys for b in names):
            found.append(theirs.get("short_name") or theirs.get("official_name") or "?")
    return found


def _registration(entry: dict, bucket: str, run_date: date, master_prefixes: set,
                  similar=(), fetch_ok: bool = True) -> dict:
    record = entry["record"]
    window = release_window(record.get("release_date"), run_date)
    out = {"action": "none", "reason": "", "release_window": window}
    if bucket == "excluded":
        out["reason"] = "対象外"
    elif bucket == "known":
        out["reason"] = "商品マスタに登録済み"
    elif bucket == "ambiguous":
        out.update(action="review", reason=f"要確認: {entry.get('reason') or ''}")
    elif window == "upcoming":
        prefix = (record.get("series_code") or "").split("-")[0]
        if prefix and prefix not in master_prefixes:
            out.update(action="review", reason=(f"新しい型番系列（{prefix}）の最初の商品。"
                                                "BOX買取の対象か一度確認する"))
        else:
            out.update(action="auto", reason=f"これから発売（発売日 {record['release_date']}）")
    elif window == "recent":
        # First seen after its release: master_registry's one recent rule.
        problem = recent_auto_problem(
            released=date.fromisoformat(record["release_date"]),
            status=record.get("release_date_status"), today=run_date,
            code=record.get("series_code") or "", known_prefixes=master_prefixes,
            fetch_complete=fetch_ok, similar=similar)
        if problem:
            out.update(action="review", reason=problem)
        else:
            out.update(action="auto", reason=(f"発売後に検知（発売日 {record['release_date']}）。"
                                              "確定日・型番・既存系列・類似なし"))
    elif window == "past":
        out.update(action="store_only", reason=(f"過去の商品（発売日 {record['release_date']}）。"
                                                "店舗の掲載があるときだけ登録"))
    else:
        out.update(action="review", reason=f"発売日が{record.get('release_date_status') or '不明'}")
    return out


def detect_new_products(records: list[dict], master_rows: list[dict], *,
                        run_date: date | None = None, fetch_ok: bool = True) -> dict:
    """Compare official records with master rows (ONE PIECE rows only).

    Match order: series code -> normalized name (exact, then loose key) -> URL.
    Returns {"new", "known", "ambiguous", "excluded"}; every entry carries the
    record, ``match`` details and ``registration`` (action auto / review /
    store_only / none, reason, release_window; policy above).  ``run_date``
    defaults to the JST date of the latest ``last_checked``.  Pure and
    idempotent.
    """
    masters = []
    for row in master_rows:
        view = _master_view(row)
        game = view.get("game_type")
        if game and game != "one_piece":
            continue
        masters.append({"view": view, "codes": _master_codes(view),
                        "names": {normalize_name(n) for n in _master_names(view)},
                        "keys": {k for k in (loose_match_key(n) for n in _master_names(view)) if k},
                        "url": canonical_url(view.get("release_source_url")),
                        "slug": url_slug(view.get("release_source_url"))})

    def label(m):
        return m["view"].get("display_name") or m["view"].get("normalized_name") or "?"

    out = {"new": [], "known": [], "ambiguous": [], "excluded": []}
    for record in records:
        entry = {"record": record, "match": None, "reason": None}
        if record.get("scope") == "excluded":
            entry["reason"] = record.get("scope_reason")
            out["excluded"].append(entry)
            continue
        code = record.get("series_code")
        by_code = [m for m in masters if code and code in m["codes"]]
        name_n = normalize_name(record.get("official_name") or "")
        short_n = normalize_name(record.get("short_name") or "")
        by_name = [m for m in masters if name_n and (name_n in m["names"] or short_n in m["names"])]
        if not by_name:
            key = loose_match_key(record.get("official_name") or "")
            by_name = [m for m in masters if key and key in m["keys"]]
        url = canonical_url(record.get("official_url"))
        slug = url_slug(record.get("official_url"))
        by_url = [m for m in masters if (url and url == m["url"]) or (slug and slug == m["slug"])]

        if record.get("scope") == "ambiguous":
            entry["reason"] = record.get("scope_reason")
            hits = by_code or by_name or by_url
            if hits:
                entry["match"] = {"by": "code" if by_code else "name" if by_name else "url",
                                  "master": [label(m) for m in hits]}
            out["ambiguous"].append(entry)
            continue
        if by_code:
            if len(by_code) == 1:
                entry["match"] = {"by": "series_code", "master": [label(by_code[0])]}
                out["known"].append(entry)
            else:
                entry["match"] = {"by": "series_code", "master": [label(m) for m in by_code]}
                entry["reason"] = "型番が商品マスタの複数行に当たる"
                out["ambiguous"].append(entry)
            continue
        for by, hits in (("name", by_name), ("url", by_url)):
            if not hits:
                continue
            entry["match"] = {"by": by, "master": [label(m) for m in hits]}
            conflicting = [m for m in hits if code and m["codes"] and code not in m["codes"]]
            if len(hits) > 1:
                entry["reason"] = "名前またはURLが商品マスタの複数行に当たる"
                out["ambiguous"].append(entry)
            elif conflicting:
                entry["reason"] = (f"名前/URLは一致するが型番が違う（公式 {code}、"
                                   f"マスタ {'・'.join(sorted(conflicting[0]['codes']))}）")
                out["ambiguous"].append(entry)
            else:
                out["known"].append(entry)
            break
        else:
            entry["reason"] = "商品マスタに型番・名前・URLのいずれも一致しない"
            out["new"].append(entry)

    if run_date is None:
        checked = [r.get("last_checked") for r in records if r.get("last_checked")]
        run_date = run_date_of(max(checked) if checked else None)
    master_prefixes = {c.split("-")[0] for m in masters for c in m["codes"]}
    others = [e for bucket in ("new", "known", "ambiguous") for e in out[bucket]]
    for bucket, entries in out.items():
        for entry in entries:
            entry["registration"] = _registration(
                entry, bucket, run_date, master_prefixes, fetch_ok=fetch_ok,
                similar=_similar(entry, others) if bucket == "new" else ())
    auto = [e for e in out["new"] if e["registration"]["action"] == "auto"]
    guard = None
    if not fetch_ok:
        guard = "公式一覧の取得が不完全なため自動登録しない"
    elif len(auto) > MAX_AUTO_PER_RUN:
        guard = (f"自動登録の候補が一度に{len(auto)}件（上限{MAX_AUTO_PER_RUN}件）。"
                 "初回取得やページ構造の変化の可能性があるため確認する")
    if guard:
        for entry in auto:
            entry["registration"].update(action="review", reason=guard)
    return out


def summarize(fetch_result: dict, detection: dict) -> dict:
    records = fetch_result.get("records") or []
    return {
        "ok": fetch_result.get("ok"), "error": fetch_result.get("error"),
        "listed": len(records),
        "in_scope": sum(1 for r in records if r.get("scope") == "in_scope"),
        "excluded": sum(1 for r in records if r.get("scope") == "excluded"),
        "ambiguous_scope": sum(1 for r in records if r.get("scope") == "ambiguous"),
        "new": len(detection["new"]), "known": len(detection["known"]),
        "ambiguous": len(detection["ambiguous"]),
        "auto": _count_action(detection, "auto"),
        "review": _count_action(detection, "review"),
        "store_only": _count_action(detection, "store_only"),
    }


def _count_action(detection: dict, action: str) -> int:
    return sum(1 for entries in detection.values() for e in entries
               if (e.get("registration") or {}).get("action") == action)
