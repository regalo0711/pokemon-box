"""商品マスタ auto-registration planner: read-only, deterministic, OFF by default.

Inputs
* the current 商品マスタ rows (header + rows, exactly as read from the sheet),
* official product records from the official-site parsers (dicts with
  official_name, short_name, game, product_type, category, series_code,
  release_date, release_date_status, jan_code, official_url, first_seen,
  last_checked, raw_category_label),
* store listings (``collected.json`` listings or PriceRecord-like dicts).

``plan`` returns the exact rows that WOULD be written (new 商品マスタ rows and
別名 cell updates) plus a review list.  Nothing here writes to a sheet; when
the kill switch (設定・ログ row 1 「商品マスタ自動登録」, default OFF) is not ON,
``plan['writes']`` is empty.

Identity rules
* Existing product IDs are never changed.  A new ID is the existing
  ``export.product_id(game, kind, normalized_name)``, so a re-run with the
  same input yields the same ID and, once registered, matches that row.
* An official record is the same product as a master row when its series
  code (型番), official URL or JAN points to exactly one row of the same game
  and kind, or its name/alias matches exactly one row.  Reprint words, URL
  changes and wording changes therefore never create a new product.
* Normal vs limited/special editions and spec variants differ in edition
  words (限定, 特別, DX, セット …); a match whose edition words differ is
  never accepted automatically.
* Anything ambiguous goes to review.  Price is never used.
"""
import argparse
import csv
import io
import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .export import product_id
from .master_import import _check_row, _sheet_row
from .normalize import loose_match_key, normalize_name
from .sheet_schema import (MASTER_COLUMNS, MASTER_HEADERS, MASTER_SHEET, column_letter,
                           display_time, header_index, product_label)
from .shops import SHOP_BY_ID

# --- kill switch ---------------------------------------------------------------
SETTING_HEADER = "商品マスタ自動登録"      # cell pair in 設定・ログ row 1 (value to its right)
SETTING_ON = "ON"


def auto_register_enabled(log_row1: list | None) -> bool:
    """True only when row 1 has exactly one 「商品マスタ自動登録」 cell whose
    right neighbour is exactly ON (half-width capitals, no spaces).  Missing,
    blank, OFF, 「on」, 「 ON」 or anything else: OFF."""
    row = list(log_row1 or [])
    if row.count(SETTING_HEADER) != 1:
        return False
    i = row.index(SETTING_HEADER)
    value = row[i + 1] if i + 1 < len(row) else ""
    return value == SETTING_ON  # 「 on 」, 「On」 etc. stay OFF (audit M8)


# --- vocabulary ----------------------------------------------------------------
CATEGORY_KINDS = {"box": ("pokemon", "box"),
                  "pokemon_sets": ("pokemon", "special_set"),
                  "one_piece_box": ("one_piece", "box")}
CATEGORY_GAME = {"box": "pokemon", "pokemon_sets": "pokemon", "one_piece_box": "one_piece"}
STORE_CATEGORY_KINDS = {"対象BOX": ("pokemon", "box"), "ワンピースBOX": ("one_piece", "box"),
                        "スペシャルセット": ("pokemon", "special_set"),
                        "スペシャルBOX": ("pokemon", "special_set"),
                        "スタートデッキ": ("pokemon", "special_set"),
                        "スターターセット": ("pokemon", "special_set")}

# Words that tell a reprint of the same product; removed before comparing names.
_REPRINT = re.compile(r"[（(【\[]?\s*(?:再販|再生産|再出荷|再入荷)(?:分|版)?\s*[）)】\]]?")
# Edition / spec words: two names that differ in these are different products.
_EDITION_WORDS = ("限定", "特別", "dx", "プレミアム", "スペシャル", "ジャンボ", "カートン",
                  "ケース", "セット", "デッキ", "コレクション", "アニバーサリー")
# Out of scope (never a BOX/set product of this comparison).
_OUT_OF_SCOPE = (
    ("カートン・ケース", re.compile(r"カートン|(?<!アタッシュ)ケース(?!セット)")),
    ("パック単品", re.compile(r"パック単品|バラパック|未開封パック|[(（]\s*\d*\s*パック\s*[)）]|1\s*パック")),
    ("シングルカード", re.compile(r"シングル|単品カード")),
    ("鑑定品（PSA等）", re.compile(r"PSA|BGS|鑑定", re.I)),
    ("海外版", re.compile(r"海外|英語版|韓国|中国|簡体|繁体|台湾|English|Korean|Chinese", re.I)),
    ("店舗独自のセット", re.compile(r"店舗独自|店舗オリジナル|オリジナルセット|福袋|まとめ売り|"
                            r"【プロモセット】|詰め合わせ")),
)
# Store-side condition words: a listing name carrying one is never an alias.
_STATE_WORDS = re.compile(r"シュリンク|テープ|輸送箱|段ボール|配送箱|バラ|開封|外装|内容物|"
                          r"店舗独自|オリジナル|福袋|まとめ|美品|傷|へこみ|凹み|"
                          r"\d+\s*box|box\s*\d|カートン|ケース(?!セット)", re.I)
_OP_CODE = re.compile(r"(?<![A-Za-z])(PEB|PRB|OP|EB|ST)\s*[-‐－ー―]?\s*(\d{1,2})(?!\d)", re.I)
# Any booster code the official parser puts in scope (a new line such as PEB
# or a future one): 【XXX-NN】 in a name, or the bare series_code field.
_OP_FORM = re.compile(r"^\s*(?:プレミアムエクストラブースター|エクストラブースター|プレミアムブースター|"
                      r"ブースターパック)\s*")
_OP_CODE_BRACKETED = re.compile(r"[【\[]\s*([A-Z]{2,4})\s*-\s*(\d{1,3})\s*[】\]]")
_OP_CODE_FIELD = re.compile(r"([A-Z]{2,4})\s*-?\s*(\d{1,3})")
_NOTE_CODE = re.compile(r"型番\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9\-]*)")
_NOTE_JAN = re.compile(r"JAN\s*[:：]?\s*(\d{8,13})")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_UNKNOWN_DATE_STATUS = ("unknown", "tbd", "未定", "未発表", "未確定")
# 備考 token holding the official release date this program wrote into 発売日
# (「公式発売日 2027/02/27」).  発売日 is changed later only while it still equals
# that token, so a date typed by hand is never overwritten.
OFFICIAL_DATE_NOTE = "公式発売日"
_NOTE_DATE = re.compile(OFFICIAL_DATE_NOTE + r" (\d{4}/\d{2}/\d{2})")
_SERIAL_EPOCH = date(1899, 12, 30)


def parser_recency(rec: dict) -> str:
    """"past" / "new" when the official parser says so, else "" (decided here
    from the release date).  Accepted keys: recency / period / past_or_new
    ("past"/"new", 「過去」/「新規」) or is_past / is_new (bool)."""
    for key in ("recency", "period", "past_or_new"):
        value = str(rec.get(key) or "").strip().lower()
        if value in ("past", "old", "過去", "過去商品"):
            return "past"
        if value in ("new", "upcoming", "recent", "新規", "新商品"):
            return "new"
    if rec.get("is_past") is True or rec.get("is_new") is False:
        return "past"
    if rec.get("is_new") is True or rec.get("is_past") is False:
        return "new"
    return ""


RECENT_DAYS = 120
MAX_AUTO_PER_RUN = 5
# A product first seen only after its release (an official fetch that failed
# for days, a delayed run) is still registered automatically when
# ``recent_auto_problem`` finds nothing against it and it was released at
# most this many days ago; older recent products stay on the review list.
RECENT_AUTO_DAYS = 30
CONFIRMED_DATE_STATUS = ("確定", "confirmed")


def series_prefix(code: str) -> str:
    """Leading letters of a series code: OP-14 → OP, PRB-02 → PRB, M2a → M, SV9a → SV."""
    found = re.match(r"[A-Z]+", str(code or "").strip().upper())
    return found.group(0) if found else ""


def recent_auto_problem(*, released: date | None, status, today: date, code: str,
                        known_prefixes, approved=(), certain: bool = True,
                        fetch_complete: bool = True, similar=()) -> str:
    """Why a product released before ``today`` (JST) may NOT be registered
    automatically; "" when it may.  One rule for both parsers and the planner:
    ALL of — the fetch was complete; the official release date is a confirmed
    full date (never 予定/未定/a month or season, even if it has passed);
    released at most RECENT_AUTO_DAYS days ago; category and master match are
    certain (``certain``); the record has an exact series code; no other
    official record or master product looks alike (``similar``); and the code's
    prefix already exists in 商品マスタ (or the code/prefix is approved in
    「自動登録の承認」) — the first product of a new series is checked once."""
    if not fetch_complete:
        return "公式一覧の取得が不完全なため自動登録しない"
    if released is None or str(status or "").strip().lower() not in CONFIRMED_DATE_STATUS:
        return f"発売日が確定日ではない（{status or '不明'}）。確認してから登録"
    days = (today - released).days
    if days > RECENT_AUTO_DAYS:
        return (f"発売済み（発売日 {released.isoformat()}、{days}日前。発売後の自動登録は"
                f"{RECENT_AUTO_DAYS}日以内のみ）。確認してから登録")
    if not certain:
        return "発売済みで、分類または商品マスタとの照合が確実でない"
    if not code:
        return "発売済みで型番がない（型番で同定できない）。確認してから登録"
    similar = sorted({s for s in similar if s})
    if similar:
        return "発売済みで、似た公式商品・既存商品あり: " + "、".join(similar)
    prefix = series_prefix(code)
    approved = {str(a).upper() for a in approved or ()}
    if prefix not in set(known_prefixes or ()) and not ({prefix, code.upper(),
                                                         code.upper().replace("-", "")} & approved):
        return (f"発売済みで、新しい型番系列（{prefix or code}）の最初の商品。"
                "BOX買取の対象か一度確認する")
    return ""
# official_pokemon policies → actions here.  store_listed: the parser found
# one exact, unique store listing (registered); official_only: a past product
# no store lists (never registered, never on the review list).
_POKEMON_POLICY = {"auto_register": "auto", "review": "review", "store_listed": "auto",
                   "official_only": "official_only", "known": "none", "out_of_scope": "none"}
_JST = timezone(timedelta(hours=9))


def registration_action(rec: dict, now: datetime, recent_days: int = RECENT_DAYS
                        ) -> tuple[str, str]:
    """(auto / review / store_only / none, reason) of a new official product.

    The parser's own decision (``registration`` = {action, reason}) wins; the
    same stateless rule is applied here for a record without one:
    upcoming (release ≥ today JST) → auto; recent (≤ ``recent_days`` before)
    → auto only if ``recent_auto_problem`` finds nothing (checked in ``plan``),
    else review; older → store_only (registered only when a store lists it);
    no confirmed date → review.
    A parser 「past」 flag → store_only."""
    given = rec.get("registration")  # official_onepiece.detect_new_products
    if isinstance(given, dict) and given.get("action") in ("auto", "review", "store_only", "none"):
        return given["action"], str(given.get("reason") or "")
    policy = rec.get("policy")  # official_pokemon.registration_policy
    if policy in _POKEMON_POLICY:
        return _POKEMON_POLICY[policy], str(rec.get("policy_reason") or "")
    if parser_recency(rec) == "past":
        return "store_only", "公式側の判定で過去の商品。店舗の掲載があるときだけ登録"
    released = _official_date(rec)
    today = now.astimezone(_JST).date()
    if released is None:
        status = rec.get("release_date_status") or "不明"
        return "review", f"発売日が{status}（確認してから登録）"
    if released >= today:
        return "auto", f"これから発売（発売日 {released.isoformat()}）"
    if (today - released).days <= recent_days:
        # Tentative: ``plan`` decides with the one recent rule
        # (recent_auto_problem: e.g. more than RECENT_AUTO_DAYS → review).
        return "auto", f"発売後に検知（発売日 {released.isoformat()}）"
    return "store_only", f"過去の商品（発売日 {released.isoformat()}）。店舗の掲載があるときだけ登録"


def approval_key(text) -> str:
    """A 「自動登録の承認」 entry: a series code (PEB-01) or a prefix (PEB)."""
    value = re.sub(r"\s+", "", normalize_name(str(text or ""))).upper()
    if re.fullmatch(r"[A-Z]{1,4}", value):
        return value
    found = _OP_CODE_FIELD.fullmatch(value)
    if found:
        return f"{found.group(1)}-{int(found.group(2)):02d}"
    return value if re.fullmatch(r"[A-Z0-9]{1,8}", value) else ""


def parse_approvals(cell) -> list[str]:
    """The 「自動登録の承認」 cell: codes separated by comma, 、, space or newline."""
    return sorted({k for k in (approval_key(x) for x in re.split(r"[\s,、;；]+", str(cell or ""))) if k})


def _approved(rec: dict, game: str, approved: set) -> bool:
    if not approved:
        return False
    code = series_code(rec.get("series_code") or "", game) or next(
        (series_code(n, game) for n in _record_names(rec) if series_code(n, game)), "")
    if not code:
        return False
    return code in approved or code.split("-")[0] in approved or code.replace("-", "") in approved


def master_date(value) -> date | None:
    """A 商品マスタ 発売日 cell (Sheets serial or YYYY/MM/DD, YYYY-MM-DD) as a
    date; None when blank or not a date (e.g. 「未定」 typed by hand)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return date.fromordinal(_SERIAL_EPOCH.toordinal() + int(value))
    found = re.fullmatch(r"\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s*", str(value or ""))
    if not found:
        return None
    try:
        return date(*map(int, found.groups()))
    except ValueError:
        return None


def _official_date(rec: dict) -> date | None:
    """The official release date only when it is a confirmed full date."""
    found = _DATE.fullmatch(rec.get("release_date") or "")
    if not found or str(rec.get("release_date_status") or "").lower() in _UNKNOWN_DATE_STATUS:
        return None
    try:
        return date(*map(int, found.groups()))
    except ValueError:
        return None


def _clean(name: str) -> str:
    return _REPRINT.sub(" ", name or "").strip()


def _norm(name: str) -> str:
    return normalize_name(_clean(name))


def _key(name: str) -> str:
    return loose_match_key(_clean(name))


def edition_words(name: str) -> frozenset:
    value = _norm(name).replace("デラックス", "dx")
    return frozenset(w for w in _EDITION_WORDS if w in value)


def series_code(text: str, game: str) -> str:
    """Canonical series code: OP-01 / EB-02 / PRB-01 / ST-10, or the Pokémon
    code upper-cased without spaces (SV11B, M2A).  "" when absent."""
    if not text:
        return ""
    if game == "one_piece":
        value = normalize_name(text).upper()
        found = (_OP_CODE.search(value) or _OP_CODE_BRACKETED.search(value)
                 or _OP_CODE_FIELD.fullmatch(value.strip()))
        return f"{found.group(1).upper()}-{int(found.group(2)):02d}" if found else ""
    value = re.sub(r"\s+", "", normalize_name(text)).upper()
    return value if re.fullmatch(r"[A-Z]{1,4}[0-9]{0,3}[A-Z]{0,2}(-[A-Z0-9]+)?", value) else ""


def normalize_url(url: str) -> str:
    """Comparable URL (scheme and www ignored); search pages are not identities."""
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc or "keyword=" in parts.query:
        return ""
    host = parts.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    path = parts.path.rstrip("/")
    if path.endswith("/index.html"):
        path = path[: -len("/index.html")]
    return host + path + (f"?{parts.query}" if parts.query else "")


def _split_urls(cell) -> list[str]:
    return [u for u in re.split(r"\s*;\s*|\s+", str(cell or "")) if u]


def _split_aliases(cell) -> list[str]:
    return [a.strip() for a in re.split(r"[\n,、;；]", str(cell or "")) if a.strip()]


# --- master index --------------------------------------------------------------
@dataclass
class Product:
    pid: str
    row_number: int
    game: str
    kind: str
    display: str
    normalized: str
    official_name: str
    aliases: list
    status: str
    release_date: object
    urls: set = field(default_factory=set)
    notes: str = ""

    @property
    def names(self) -> list[str]:
        return [n for n in (self.normalized, self.display, self.official_name, *self.aliases)
                if isinstance(n, str) and n.strip()]


class MasterIndex:
    """Lookups over 商品マスタ by name, loose key, series code, URL and JAN."""

    def __init__(self, rows: list[list]):
        if not rows:
            raise ValueError("商品マスタ is empty")
        self.header = list(rows[0])
        self.cols = header_index(self.header, MASTER_COLUMNS)
        self.products: dict[str, Product] = {}
        self.by_name = defaultdict(set)
        self.by_key = defaultdict(set)
        self.by_series = defaultdict(set)
        self.by_url = defaultdict(set)
        self.by_jan = defaultdict(set)
        self.last_row = 1
        for n, row in enumerate(rows[1:], start=2):
            row = (list(row) + [""] * len(self.header))[:len(self.header)]
            if any(v not in (None, "") for v in row):
                self.last_row = n
            self.add_row(row, n)

    def add_row(self, row: list, row_number: int) -> None:
        c = self.cols
        pid = row[c["product_id"]]
        if not pid:
            if any(v not in (None, "") for v in row):
                raise ValueError("unidentified product master row")
            return
        if pid in self.products:
            raise ValueError(f"duplicate master product_id: {pid}")
        game, kind = row[c["game_type"]], row[c["product_type"]]
        p = Product(pid, row_number, game, kind, str(row[c["display_name"]] or ""),
                    str(row[c["normalized_name"]] or ""), str(row[c["official_name"]] or ""),
                    _split_aliases(row[c["aliases"]]), str(row[c["registration_status"]] or ""),
                    row[c["release_date"]])
        p.notes = str(row[c["notes"]] or "")
        self.products[pid] = p
        for name in p.names:
            self.by_name[(game, kind, _norm(name))].add(pid)
            key = _key(name)
            if key:
                self.by_key[(game, kind, key)].add(pid)
            if game == "one_piece":
                code = series_code(name, game)
                if code:
                    self.by_series[(game, kind, code)].add(pid)
        notes = str(row[c["notes"]] or "")
        for code in _NOTE_CODE.findall(notes):
            code = series_code(code, game)
            if code:
                self.by_series[(game, kind, code)].add(pid)
        for jan in _NOTE_JAN.findall(notes):
            self.by_jan[jan].add(pid)
        for url in _split_urls(row[c["release_source_url"]]):
            u = normalize_url(url)
            if u:
                p.urls.add(u)
                self.by_url[u].add(pid)

    def names_any_kind(self, game: str, name: str) -> dict[tuple, set]:
        n = _norm(name)
        return {k: v for k, v in self.by_name.items() if k[0] == game and k[2] == n}


def _compatible(names: list[str], product: Product) -> bool:
    """Edition words of a record name equal those of one of the product's names."""
    theirs = {edition_words(n) for n in product.names}
    return any(edition_words(n) in theirs for n in names if n)


# --- official records ----------------------------------------------------------
@dataclass
class Decision:
    record: dict
    outcome: str  # existing / auto_register / needs_review / excluded / not_listed / duplicate
    reason: str = ""
    pid: str = ""
    method: str = ""
    game: str = ""
    kind: str = ""
    row: dict | None = None  # the new 商品マスタ row (internal keys) for auto_register

    def summary(self) -> dict:
        r = self.record
        return {"outcome": self.outcome, "reason": self.reason, "product_id": self.pid,
                "method": self.method, "official_name": r.get("official_name") or "",
                "short_name": r.get("short_name") or "", "category": official_category(r),
                "series_code": r.get("series_code") or "",
                "release_date": r.get("release_date") or "",
                "official_url": r.get("official_url") or ""}


def _record_names(rec: dict) -> list[str]:
    return [n for n in (rec.get("short_name"), rec.get("official_name"))
            if isinstance(n, str) and n.strip()]


def _out_of_scope(names: list[str]) -> str:
    for label, pattern in _OUT_OF_SCOPE:
        if any(pattern.search(unicodedata_nfkc(n)) for n in names):
            return label
    return ""


def unicodedata_nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


_ERA = re.compile(r"ソード&シールド|ソードシールド|スカーレット&バイオレット|スカーレットバイオレット|"
                  r"サン&ムーン|サンムーン|(?<![a-z])(?:sm|xy|bw|dp|adv|pcg|mega)(?![a-z])")


def _era_words(name: str) -> set:
    return set(_ERA.findall(_norm(name).replace("＆", "&")))


def match_official(rec: dict, index: MasterIndex, shared_urls: frozenset = frozenset()) -> Decision:
    """Existing product, or why not.  outcome is existing / needs_review / new."""
    game, kind = CATEGORY_KINDS[official_category(rec)]
    names = _record_names(rec)
    strong: dict[str, set] = {}
    ambiguous_strong = []
    code = series_code(rec.get("series_code") or "", game)
    if not code and game == "one_piece":
        code = next((series_code(n, game) for n in names if series_code(n, game)), "")
    # A Pokémon special set often shares its expansion's code: code only for BOXes.
    if code and kind == "box":
        pids = index.by_series.get((game, kind, code), set())
        if pids:
            (strong.__setitem__("型番", pids) if len(pids) == 1
             else ambiguous_strong.append("型番"))
    url = normalize_url(rec.get("official_url") or "")
    # A page that lists several official products identifies none of them.
    if url and url not in shared_urls and index.by_url.get(url):
        pids = {p for p in index.by_url[url]
                if (index.products[p].game, index.products[p].kind) == (game, kind)}
        if len(pids) == 1:
            strong["公式URL"] = pids
        elif pids:
            ambiguous_strong.append("公式URL")
    jan = re.sub(r"\D", "", str(rec.get("jan_code") or ""))
    if jan and index.by_jan.get(jan):
        pids = {p for p in index.by_jan[jan]
                if (index.products[p].game, index.products[p].kind) == (game, kind)}
        if len(pids) == 1:
            strong["JAN"] = pids
        elif pids:
            ambiguous_strong.append("JAN")
    exact = set().union(*[index.by_name.get((game, kind, _norm(n)), set()) for n in names])
    keys = [k for k in (_key(n) for n in names) if k]
    fuzzy = set().union(*[index.by_key.get((game, kind, k), set()) for k in keys])

    def decide(pid: str, method: str) -> Decision:
        product = index.products[pid]
        if not _compatible(names, product):
            return Decision(rec, "needs_review", f"{method}は一致するが版・仕様の語が異なる"
                            f"（既存: {product.display}）", pid, method, game, kind)
        return Decision(rec, "existing", "", pid, method, game, kind)

    strong_pids = set().union(*strong.values()) if strong else set()
    if len(strong_pids) > 1:
        return Decision(rec, "needs_review", "型番・公式URL・JANが別々の既存商品を指す",
                        game=game, kind=kind)
    if strong_pids:
        pid = next(iter(strong_pids))
        others = exact - {pid}
        if others:
            return Decision(rec, "needs_review", "名前が別の既存商品と一致: " +
                            "、".join(sorted(index.products[p].display for p in others)),
                            pid, "", game, kind)
        return decide(pid, "・".join(sorted(strong)) + "一致")
    if ambiguous_strong:
        return Decision(rec, "needs_review",
                        "・".join(ambiguous_strong) + "が複数の既存商品に一致", game=game, kind=kind)
    if len(exact) == 1:
        return decide(next(iter(exact)), "名前一致")
    if len(exact) > 1:
        return Decision(rec, "needs_review", "名前が複数の既存商品に一致", game=game, kind=kind)
    if len(fuzzy) == 1:
        pid = next(iter(fuzzy))
        # The loose key drops era words (ソード&シールド, MEGA …) that do tell
        # two products apart when the short name carries them.
        era = _era_words(rec.get("short_name") or "")
        if era and not any(era <= _era_words(n) for n in index.products[pid].names):
            return Decision(rec, "needs_review", "表記ゆれでは一致するがシリーズ名が異なる（既存: "
                            f"{index.products[pid].display}）", pid, "", game, kind)
        return decide(pid, "表記ゆれ一致")
    if len(fuzzy) > 1:
        return Decision(rec, "needs_review", "表記ゆれが複数の既存商品に一致", game=game, kind=kind)
    # Same name under another kind of the same game (e.g. BOX vs set).
    for n in names:
        for (g, k, _), pids in index.names_any_kind(game, n).items():
            if k != kind and pids:
                return Decision(rec, "needs_review", f"同じ名前が別の商品区分（{product_label(g, k)}）"
                                "に登録済み", game=game, kind=kind)
    near = _near_duplicates(keys, game, kind, index)
    if near:
        return Decision(rec, "needs_review", "似た名前の既存商品あり: " + "、".join(near),
                        game=game, kind=kind)
    return Decision(rec, "new", "", game=game, kind=kind)


def _upcoming_undated(rec: dict, released: date | None) -> bool:
    """A parser's auto for a product without a date that is not yet released
    (Pokémon 「発売日未定」 without a year): the upcoming rule, not the recent one."""
    return released is None and rec.get("release_phase") == "upcoming"


def _known_prefixes(index: MasterIndex, decisions: list) -> dict[str, set]:
    """Series-code prefixes already in 商品マスタ, per game: codes of master
    rows (name or 備考 型番) and codes of official records that matched an
    existing master product in this check (Pokémon rows carry no code)."""
    out: dict[str, set] = defaultdict(set)
    for (game, _, code) in index.by_series:
        if series_prefix(code):
            out[game].add(series_prefix(code))
    for d in decisions:
        if d.outcome == "existing" and d.game:
            prefix = series_prefix(series_code(d.record.get("series_code") or "", d.game))
            if prefix:
                out[d.game].add(prefix)
    return out


def _similar_official(d: Decision, decisions: list) -> list[str]:
    """Other official records of this check (same game, not excluded) with the
    same series code or a name equal to / containing / contained in this one."""
    code = series_code(d.record.get("series_code") or "", d.game)
    mine = {k for k in (_key(n) for n in _record_names(d.record)) if len(k) >= 3}
    found = []
    for other in decisions:
        if other is d or other.outcome in ("excluded", "duplicate") \
                or (other.record.get("game") or other.game) != d.game:
            continue
        theirs = {k for k in (_key(n) for n in _record_names(other.record)) if len(k) >= 3}
        same_code = code and series_code(other.record.get("series_code") or "", d.game) == code
        if same_code or any(a == b or a in b or b in a for a in mine for b in theirs):
            found.append(other.record.get("short_name") or other.record.get("official_name") or "?")
    return found


def _near_duplicates(keys: list[str], game: str, kind: str, index: MasterIndex) -> list[str]:
    found = set()
    for (g, k, key), pids in index.by_key.items():
        if (g, k) != (game, kind) or len(key) < 3:
            continue
        for mine in keys:
            if len(mine) >= 3 and mine != key and (mine in key or key in mine):
                found.update(index.products[p].display for p in pids)
    return sorted(found)


def _new_row(rec: dict, game: str, kind: str) -> dict:
    """The 商品マスタ row (internal keys) for a certain new product."""
    short = (rec.get("short_name") or "").strip()
    official = (rec.get("official_name") or "").strip()
    code = series_code(rec.get("series_code") or "", game)
    if game == "one_piece":
        base = short or official
        display = base if series_code(base, game) == code else f"{base}【{code}】"
        normalized = normalize_name(code)
    else:
        display = short or official
        normalized = normalize_name(display)
    found = _DATE.fullmatch(rec.get("release_date") or "")
    notes = ["公式サイトから自動登録"]
    if rec.get("first_seen"):
        notes.append(f"検知 {rec['first_seen']}")
    if code:
        notes.append(f"型番 {code}")
    jan = re.sub(r"\D", "", str(rec.get("jan_code") or ""))
    if jan:
        notes.append(f"JAN: {jan}")
    if found:
        notes.append(f"{OFFICIAL_DATE_NOTE} {'/'.join(found.groups())}")
    else:
        notes.append("発売日は空欄（公式に発売日の記載なし）")
    if rec.get("raw_category_label"):
        notes.append(f"公式分類 {rec['raw_category_label']}")
    return {"display_name": display, "product_label": product_label(game, kind),
            "release_date": "/".join(found.groups()) if found else "",
            "aliases": "", "registration_status": "確定", "notes": "。".join(notes),
            "product_id": product_id(game, kind, normalized), "normalized_name": normalized,
            "game_type": game, "product_type": kind,
            "release_source_url": (rec.get("official_url") or "").strip(),
            "official_name": official}


_SCOPE_CATEGORY = {("pokemon", "box"): "box", ("pokemon", "special_set"): "pokemon_sets",
                   ("one_piece", "box"): "one_piece_box"}


# Japanese labels an interim parser output used for ``category``.
_CATEGORY_LABELS = {"BOX": "box", "ポケカBOX": "box", "ポケカセット": "pokemon_sets",
                    "ワンピBOX": "one_piece_box", "ワンピースBOX": "one_piece_box", "対象外": None}


def official_category(rec: dict):
    """``category`` as agreed; for a record without that key (an interim
    parser output), derived from scope + game + product_type.  Returns a
    category key, None (out of scope) or "ambiguous"."""
    scope = rec.get("scope")
    if scope == "ambiguous" or rec.get("ambiguity"):
        return "ambiguous"
    if "category" in rec:
        category = rec["category"]
        return _CATEGORY_LABELS.get(category, category)
    if scope == "in_scope":
        return _SCOPE_CATEGORY.get((rec.get("game"), rec.get("product_type")), "ambiguous")
    return None


def classify_official(rec: dict, index: MasterIndex,
                      shared_urls: frozenset = frozenset()) -> Decision:
    names = _record_names(rec)
    category = official_category(rec)
    if category == "ambiguous":
        return Decision(rec, "needs_review", "公式側で対象範囲が曖昧: " +
                        str(rec.get("ambiguity") or rec.get("scope_reason")
                            or rec.get("raw_category_label") or ""))
    if category is None:
        # Misclassification guard: excluded officially, but a known product name.
        game = rec.get("game") or ""
        for n in names:
            if any(index.names_any_kind(game, n).values()):
                return Decision(rec, "needs_review", "公式分類は対象外だが既存商品と同名")
        return Decision(rec, "excluded", "対象外: " +
                        str(rec.get("exclude_reason") or rec.get("raw_category_label")
                            or rec.get("product_type") or "不明"))
    if category not in CATEGORY_KINDS:
        return Decision(rec, "needs_review", f"不明な商品区分: {category}")
    if rec.get("game") != CATEGORY_GAME[category]:
        return Decision(rec, "needs_review", f"ゲーム種別と商品区分が矛盾（{rec.get('game')}/{category}）")
    if not names:
        return Decision(rec, "needs_review", "公式商品名がない")
    scope = _out_of_scope(names)
    if scope:
        return Decision(rec, "needs_review", f"分類は対象だが名前が対象外の形態（{scope}）")
    game, kind = CATEGORY_KINDS[category]
    if kind == "box" and any(re.search(r"セット|デッキ", _norm(n)) for n in names):
        return Decision(rec, "needs_review", "BOXに分類されているが名前がセット・デッキ",
                        game=game, kind=kind)
    decision = match_official(rec, index, shared_urls)
    if decision.outcome != "new":
        return decision
    missing = []
    if not (rec.get("official_url") or "").strip():
        missing.append("公式URL")
    if game == "one_piece" and not series_code(rec.get("series_code") or "", game):
        missing.append("型番")
    if not (rec.get("short_name") or "").strip():
        missing.append("略称")
    if missing:
        return Decision(rec, "needs_review", "必要な情報がない: " + "・".join(missing),
                        game=game, kind=kind)
    date_text = rec.get("release_date") or ""
    if date_text:
        found = _DATE.fullmatch(date_text)
        try:
            ok = bool(found) and bool(date(*map(int, found.groups())))
        except ValueError:
            ok = False
        if not ok:
            return Decision(rec, "needs_review", f"発売日の形式が不正: {date_text}",
                            game=game, kind=kind)
        if str(rec.get("release_date_status") or "").lower() in _UNKNOWN_DATE_STATUS:
            return Decision(rec, "needs_review", "発売日があるのに状態が未定", game=game, kind=kind)
    short, official = (rec.get("short_name") or ""), (rec.get("official_name") or "")
    if game == "one_piece":
        # The official booster form word (プレミアムエクストラブースター …) is
        # the product type, not an edition: the short name drops it.
        official = _OP_FORM.sub("", official, count=1)
    if official and edition_words(short) != edition_words(official):
        return Decision(rec, "needs_review", "略称と正式名称で版・形態の語が異なる"
                        f"（略称「{short}」）", game=game, kind=kind)
    if kind == "special_set" and not re.search(r"セット|デッキ|box|ボックス|パック", _norm(short)):
        return Decision(rec, "needs_review", "セットの略称に商品形態（セット・デッキ・BOX）の語がない",
                        game=game, kind=kind)
    row = _new_row(rec, game, kind)
    try:
        _check_row(row, "auto")
    except ValueError as exc:
        return Decision(rec, "needs_review", f"行の検証エラー: {exc}", game=game, kind=kind)
    return Decision(rec, "auto_register", "", row["product_id"], "新規", game, kind, row)


# --- store listings -------------------------------------------------------------
@dataclass
class Listing:
    shop_id: str
    raw_name: str
    product_name: str
    game: str
    kind: str
    category: str
    fetched_at: str
    in_scope: bool
    note: str


def listing_from_dict(d: dict) -> Listing | None:
    """A collected.json listing, or a PriceRecord-like dict."""
    if d.get("game_type"):
        game, kind = d["game_type"], d["product_type"]
        in_scope = bool(d.get("price_group"))
    else:
        gk = STORE_CATEGORY_KINDS.get(d.get("category") or "")
        game, kind = gk if gk else ("", "")
        in_scope = bool(gk) and bool(d.get("price_group"))
    return Listing(d.get("shop_id", ""), d.get("raw_name", ""), d.get("product_name", ""),
                   game, kind, d.get("category") or "", d.get("fetched_at", ""),
                   in_scope, d.get("note") or "")


def match_listing(listing: Listing, index: MasterIndex) -> tuple[str, str]:
    """(product_id, "") when the listing resolves like publish does; else ("", reason)."""
    key3 = (listing.game, listing.kind, listing.product_name)
    direct = product_id(*key3)
    exact = index.by_name.get(key3, set())
    if direct in index.products:
        return (direct, "") if not exact - {direct} else ("", "同じ名前が複数の商品に一致（商品マスタ要確認）")
    if len(exact) == 1:
        return next(iter(exact)), ""
    if len(exact) > 1:
        return "", "同じ名前が複数の商品に一致（商品マスタ要確認）"
    key = loose_match_key(listing.product_name)
    if not key:
        return "", "名前が汎用的（第N弾・シリーズ名のみ等）で完全一致のみ対象"
    fuzzy = index.by_key.get((listing.game, listing.kind, key), set())
    if len(fuzzy) == 1:
        return next(iter(fuzzy)), ""
    if len(fuzzy) > 1:
        return "", "表記ゆれが複数の商品に一致（自動で決めない）"
    return "", "商品マスタに該当なし"


def _official_for_listing(listing: Listing, decisions: list[Decision]) -> tuple[list, str]:
    """Official decisions that identify a store listing with certainty."""
    pool = [d for d in decisions if (d.game, d.kind) == (listing.game, listing.kind)
            and d.outcome in ("existing", "auto_register", "needs_review", "not_listed")]
    if listing.game == "one_piece":
        code = series_code(listing.product_name, "one_piece") or series_code(listing.raw_name, "one_piece")
        if code:
            hits = [d for d in pool if series_code(d.record.get("series_code") or "", "one_piece") == code]
            return hits, "型番"
    name = _norm(listing.product_name)
    hits = [d for d in pool if name in {_norm(n) for n in _record_names(d.record)}]
    if hits:
        return hits, "名前"
    key = loose_match_key(listing.product_name)
    if key:
        hits = [d for d in pool if key in {_key(n) for n in _record_names(d.record)}]
        return hits, "表記ゆれ"
    return [], ""


def alias_problem(name: str, pid: str, game: str, kind: str, index: MasterIndex,
                  product_names: list[str]) -> str:
    """Why a store name cannot become an alias of ``pid`` ("" when it can)."""
    if _STATE_WORDS.search(unicodedata_nfkc(name)):
        return "状態・数量・店舗独自の語を含む名前は別名にしない"
    if not loose_match_key(name):
        return "汎用的な名前（第N弾など）は別名にしない"
    others = (index.by_name.get((game, kind, normalize_name(name)), set()) |
              index.by_key.get((game, kind, loose_match_key(name)), set())) - {pid}
    if others:
        return "別名が他の商品と衝突: " + "、".join(sorted(index.products[p].display for p in others))
    theirs = {edition_words(n) for n in product_names}
    if edition_words(name) not in theirs:
        return "版・仕様の語が商品と異なる（通常版／限定版などの可能性）"
    return ""


# --- 発売日 of existing products ---------------------------------------------------
_STRONG_METHODS = ("型番", "公式URL", "JAN")


def release_date_changes(decisions: list[Decision], index: MasterIndex) -> tuple[list, list]:
    """(updates, conflicts) for 発売日 of existing products.

    Only a product identified by 型番, 公式URL or JAN (never by name alone)
    with a confirmed official date is considered:
    * 発売日 blank → filled, and 備考 gets 「公式発売日 YYYY/MM/DD」;
    * 発売日 equal to the official date → nothing;
    * 発売日 different, but still equal to the 備考 token (this program wrote
      it and nobody changed it) → the official date changed: both updated;
    * otherwise (typed by hand, 「未定」 etc.) → never changed; a conflict
      for the review list."""
    updates, conflicts, seen = [], [], set()
    for d in decisions:
        if d.outcome != "existing" or not d.pid or d.pid in seen:
            continue
        if not any(m in d.method for m in _STRONG_METHODS):
            continue
        official = _official_date(d.record)
        if official is None:
            continue
        seen.add(d.pid)
        product = index.products[d.pid]
        cell = product.release_date
        current = master_date(cell)
        if current == official:
            continue
        token = _NOTE_DATE.search(product.notes)
        written = master_date(token.group(1)) if token else None
        text = official.strftime("%Y/%m/%d")
        if cell in ("", None) or (current is not None and written == current):
            if token:
                notes = product.notes.replace(token.group(0), f"{OFFICIAL_DATE_NOTE} {text}")
            else:
                notes = "。".join(x for x in (product.notes.rstrip("。"),
                                              f"{OFFICIAL_DATE_NOTE} {text}") if x)
            row = product.row_number
            date_col, notes_col = index.cols["release_date"], index.cols["notes"]
            from .master_import import release_serial
            updates.append({
                "product_id": d.pid, "display_name": product.display, "row_number": row,
                "before": "" if cell in ("", None) else (current.strftime("%Y/%m/%d")
                                                         if current else str(cell)),
                "after": text, "reason": "空欄を補完" if cell in ("", None) else "公式の発売日が変更",
                "writes": [
                    {"range": f"'{MASTER_SHEET}'!{column_letter(date_col)}{row}",
                     "values": [[release_serial(text)]]},
                    {"range": f"'{MASTER_SHEET}'!{column_letter(notes_col)}{row}",
                     "values": [[notes]]}]})
        else:
            shown = current.strftime("%Y/%m/%d") if current else str(cell)
            conflicts.append({"product_id": d.pid, "display_name": product.display,
                              "master": shown, "official": text,
                              "official_url": d.record.get("official_url") or "",
                              "reason": f"公式の発売日 {text} が商品マスタ（{shown}）と異なる。"
                                        "手入力を優先し変更していない"})
    return updates, conflicts


# --- the plan -------------------------------------------------------------------
REVIEW_HEADERS = ["検知日時", "店舗名", "店舗掲載名", "商品候補", "商品区分", "未照合理由",
                  "公式URL", "確認状態", "登録結果"]


def _when(text: str, now: datetime) -> str:
    try:
        value = datetime.fromisoformat(text) if text else now
    except ValueError:
        value = now
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return display_time(value)



def plan(master_rows: list[list], *, official_records=(), listings=(), enabled: bool = False,
         now: datetime | None = None, recent_days: int = RECENT_DAYS,
         approved_codes=()) -> dict:
    """Read-only dry plan.  Same input → same output (sorted, deterministic).

    A certain new product is registered when ``registration_action`` says
    auto (upcoming: released on or after today, JST), when its series code is
    in ``approved_codes`` (the operator's 「自動登録の承認」 list) and it would
    otherwise be reviewed, or when it is a past product a store listing names.
    Recent and undated products go to review; past products nobody lists
    are reported as not_listed, so the official back catalogue never floods
    商品マスタ.  More than MAX_AUTO_PER_RUN at once: all reviewed."""
    now = now or datetime.now(timezone.utc)
    index = MasterIndex(master_rows)
    header, cols = index.header, index.cols

    # 1. official records
    urls = Counter(normalize_url(r.get("official_url") or "") for r in official_records)
    shared = frozenset(u for u, n in urls.items() if u and n > 1)
    decisions = [classify_official(r, index, shared) for r in official_records]
    # Several different official products resolving to one existing product:
    # a page/alias shared by variants (e.g. two starter sets).  Never decided
    # automatically; the same product listed twice (reprint) stays existing.
    by_existing: dict[str, list[Decision]] = defaultdict(list)
    for d in decisions:
        if d.pid and d.outcome in ("existing", "needs_review"):
            by_existing[d.pid].append(d)
    for pid, group in by_existing.items():
        if len({_norm(d.record.get("short_name") or d.record.get("official_name") or "")
                for d in group}) > 1:
            for d in group:
                if d.outcome == "existing":
                    d.outcome, d.reason = "needs_review", (
                        f"複数の公式商品が同じ既存商品（{index.products[pid].display}）に一致")
    by_pid: dict[str, list[Decision]] = defaultdict(list)
    for d in decisions:
        if d.outcome == "auto_register":
            by_pid[d.pid].append(d)
    for pid, group in by_pid.items():
        if len(group) > 1:
            urls = {normalize_url(d.record.get("official_url") or "") for d in group}
            if len(urls) == 1 and len({json.dumps(d.row, sort_keys=True) for d in group}) == 1:
                for d in group[1:]:
                    d.outcome, d.reason = "duplicate", f"同じ公式商品が重複（{pid}）"
            else:
                for d in group:
                    d.outcome, d.reason = "needs_review", "同じ商品IDになる公式商品が複数（内容が異なる）"
    # New candidates whose names collide with each other: never auto.
    auto = sorted((d for d in decisions if d.outcome == "auto_register"), key=lambda d: d.pid)
    owners = defaultdict(set)
    for d in auto:
        for n in [d.row["normalized_name"], d.row["display_name"], *_record_names(d.record)]:
            owners[(d.game, d.kind, "n", _norm(n))].add(d.pid)
            if _key(n):
                owners[(d.game, d.kind, "k", _key(n))].add(d.pid)
    clash = {p for pids in owners.values() if len(pids) > 1 for p in pids}
    for d in auto:
        if d.pid in clash:
            d.outcome, d.reason = "needs_review", "同じバッチの別の新商品と名前が近い"
    # Past vs new (see ``registration_action``); an approved series code
    # turns a review into a registration (never an incomplete fetch).
    approved = {a for a in (approval_key(x) for x in approved_codes) if a}
    today = now.astimezone(_JST).date()
    known_prefixes = _known_prefixes(index, decisions)
    for d in auto:
        action, why = registration_action(d.record, now, recent_days)
        released = _official_date(d.record)
        if action == "auto" and d.record.get("policy") != "store_listed" \
                and (released is None or released < today) \
                and not _upcoming_undated(d.record, released):
            # Released already (first seen late): the one recent rule decides.
            problem = recent_auto_problem(
                released=released, status=d.record.get("release_date_status"), today=today,
                code=series_code(d.record.get("series_code") or "", d.game),
                known_prefixes=known_prefixes.get(d.game, set()), approved=approved,
                certain=True, fetch_complete=not d.record.get("fetch_incomplete"),
                similar=_similar_official(d, decisions))
            if problem:
                action, why = "review", problem
            else:
                why = (f"発売後に検知（発売日 {released.isoformat()}、{(today - released).days}日前）。"
                       "確定日・型番・既存系列・類似なしのため自動登録")
                d.method = "新規（発売後の検知）"
        if d.record.get("fetch_incomplete"):
            # A list that did not load completely never registers anything,
            # whatever the parser decided and whatever was approved.
            action, why = "review", "公式一覧の取得が不完全なため自動登録しない（" + (
                why or "判断なし") + "）"
        elif action == "review" and _approved(d.record, d.game, approved) \
                and "不完全" not in why:
            action, d.method = "auto", "新規（承認済みの型番）"
        if action == "auto":
            continue
        if action == "store_only":
            d.outcome, d.reason = "not_listed", why or "過去の商品で店舗掲載なし"
        elif action == "official_only":
            d.outcome, d.reason = "not_listed", why or "過去の商品で店舗掲載なし（公式情報のみ）"
            d.method = "official_only"  # the parser already checked the listings
        elif action == "review":
            d.outcome, d.reason = "needs_review", why or "公式側の判定で要確認"
        else:
            d.outcome, d.reason = "needs_review", (
                f"公式側の判定（{action}）と商品マスタ照合（新商品）が一致しない")
    auto = [d for d in auto if d.outcome == "auto_register"]
    if len(auto) > MAX_AUTO_PER_RUN:
        for d in auto:
            d.outcome, d.reason = "needs_review", (
                f"自動登録の候補が一度に{len(auto)}件（上限{MAX_AUTO_PER_RUN}件）。"
                "公式一覧の解析異常の可能性があるため確認する")
    parsed = [listing_from_dict(x) for x in listings]
    for listing in parsed:
        if not listing.in_scope or match_listing(listing, index)[0]:
            continue
        hits, _ = _official_for_listing(listing, decisions)
        if len({id(d) for d in hits}) == 1 and hits[0].outcome == "not_listed" \
                and hits[0].method != "official_only":
            hits[0].outcome, hits[0].reason, hits[0].method = "auto_register", "", "新規（店舗掲載あり）"
    auto = sorted((d for d in decisions if d.outcome == "auto_register"), key=lambda d: d.pid)

    # Register the new rows in a working index so store listings and the
    # collision check see them exactly as publish would after the write.
    work = MasterIndex(master_rows)
    new_rows: dict[str, list] = {}
    next_row = index.last_row + 1
    for d in auto:
        values = _sheet_row(d.row, header, cols)
        work.add_row(values, next_row)
        new_rows[d.pid] = values
        next_row += 1

    # 2. store listings
    review: list[dict] = []
    store = {"listings": 0, "matched": 0, "excluded": Counter(), "unmatched": []}
    alias_add: dict[str, list[str]] = defaultdict(list)
    seen = set()
    for listing in parsed:
        store["listings"] += 1
        label = SHOP_BY_ID[listing.shop_id].label if listing.shop_id in SHOP_BY_ID else listing.shop_id
        if not listing.in_scope:
            store["excluded"][f"{label}｜{listing.category or '分類なし'}｜{listing.note or '比較対象外'}"] += 1
            continue
        pid, reason = match_listing(listing, index)
        if pid:
            store["matched"] += 1
            continue
        k = (listing.shop_id, listing.game, listing.kind, listing.product_name)
        if k in seen:
            continue
        seen.add(k)
        entry = {"shop": label, "raw_name": listing.raw_name, "product_name": listing.product_name,
                 "label": product_label(listing.game, listing.kind), "reason": reason,
                 "fetched_at": listing.fetched_at, "candidate": "", "official_url": "",
                 "action": "要確認", "result": "未登録（要確認）"}
        hits, how = _official_for_listing(listing, decisions) if decisions else ([], "")
        targets = {(d.outcome, d.pid) for d in hits}
        if len(targets) == 1 and hits[0].outcome in ("existing", "auto_register") and hits[0].pid:
            d = hits[0]
            product = work.products[d.pid]
            entry["candidate"] = product.display
            entry["official_url"] = d.record.get("official_url") or ""
            alias = listing.raw_name if normalize_name(listing.raw_name) == listing.product_name \
                else listing.product_name
            problem = alias_problem(alias, d.pid, listing.game, listing.kind, work,
                                    product.names + _record_names(d.record))
            if problem:
                entry["reason"] += f"／公式で同定（{how}）したが別名にしない: {problem}"
            elif normalize_name(alias) in {_norm(n) for n in product.names}:
                entry.update(action="一致済み", result="照合可能（新商品の行で一致）")
            else:
                alias_add[d.pid].append(alias)
                work.by_name[(listing.game, listing.kind, normalize_name(alias))].add(d.pid)
                if loose_match_key(alias):
                    work.by_key[(listing.game, listing.kind, loose_match_key(alias))].add(d.pid)
                entry.update(action="別名追加", result=f"別名追加予定（{d.pid}）")
        elif len(targets) > 1:
            entry["reason"] += "／公式商品が複数該当（自動で決めない）"
        elif hits:
            entry["candidate"] = hits[0].record.get("short_name") or hits[0].record.get("official_name") or ""
            entry["official_url"] = hits[0].record.get("official_url") or ""
            entry["reason"] += f"／公式商品は要確認: {hits[0].reason}"
        store["unmatched"].append(entry)

    # 3. 発売日 of existing products (see ``release_date_changes``)
    date_updates, date_conflicts = release_date_changes(decisions, index)

    # 4. rows to write
    alias_col = cols["aliases"]
    appends, updates = [], []
    for d in auto:
        values = list(new_rows[d.pid])
        added = sorted(set(alias_add.pop(d.pid, [])))
        if added:
            values[alias_col] = "\n".join(added)
        appends.append(values)
    for pid in sorted(alias_add):
        product = index.products[pid]
        before = "\n".join(product.aliases)
        added = [a for a in sorted(set(alias_add[pid])) if a not in product.aliases]
        if not added:
            continue
        after = "\n".join([*product.aliases, *added])
        cell = f"'{MASTER_SHEET}'!{column_letter(alias_col)}{product.row_number}"
        updates.append({"product_id": pid, "display_name": product.display,
                        "row_number": product.row_number, "range": cell,
                        "before": before, "after": after, "added": added})

    # Final collision check, the same rule master_import enforces.
    final = MasterIndex([header, *master_rows[1:], *appends])
    for u in updates:
        for a in u["added"]:
            p = final.products[u["product_id"]]
            final.by_name[(p.game, p.kind, normalize_name(a))].add(p.pid)
            if loose_match_key(a):
                final.by_key[(p.game, p.kind, loose_match_key(a))].add(p.pid)
    # Only collisions this plan creates (an older fuzzy overlap stays as it is).
    before = {**{("n", *k): v for k, v in index.by_name.items()},
              **{("k", *k): v for k, v in index.by_key.items()}}
    collisions = sorted(
        f"{k}: {sorted(v)}" for tag, table in (("n", final.by_name), ("k", final.by_key))
        for k, v in table.items() if len(v) > 1 and v != before.get((tag, *k)))
    if collisions:
        raise ValueError("planned rows would make a name ambiguous:\n" + "\n".join(collisions))

    start = index.last_row + 1
    last = column_letter(len(header) - 1)
    master_appends = [{"row_number": start + i, "range": f"'{MASTER_SHEET}'!A{start + i}:{last}{start + i}",
                       "values": v} for i, v in enumerate(appends)]

    # 5. review surface rows
    state_auto = "自動登録予定" if enabled else "自動登録OFF（書き込まない）"
    for d in sorted(decisions, key=lambda d: (d.outcome, d.pid, d.record.get("official_name") or "")):
        if d.outcome not in ("auto_register", "needs_review"):
            continue
        rec = d.record
        review.append({
            "検知日時": _when(rec.get("first_seen") or "", now), "店舗名": "公式サイト",
            "店舗掲載名": "", "商品候補": (d.row or {}).get("display_name") or rec.get("short_name")
            or rec.get("official_name") or "",
            "商品区分": product_label(d.game, d.kind) if d.game else
            f"区分未定（{rec.get('raw_category_label') or rec.get('game') or '不明'}）",
            "未照合理由": d.reason or "商品マスタに該当なし（公式で新商品）",
            "公式URL": rec.get("official_url") or "",
            "確認状態": state_auto if d.outcome == "auto_register" else "未確認",
            "登録結果": f"登録予定（{d.pid}）" if d.outcome == "auto_register" else "未登録（要確認）"})
    for e in store["unmatched"]:
        status = {"別名追加": state_auto, "一致済み": "確認不要"}.get(e["action"], "未確認")
        review.append({"検知日時": _when(e["fetched_at"], now), "店舗名": e["shop"],
                       "店舗掲載名": e["raw_name"], "商品候補": e["candidate"], "商品区分": e["label"],
                       "未照合理由": e["reason"], "公式URL": e["official_url"],
                       "確認状態": status, "登録結果": e["result"]})

    writes = []
    if enabled:
        writes = [{"range": a["range"], "values": [a["values"]]} for a in master_appends] + \
                 [{"range": u["range"], "values": [[u["after"]]]} for u in updates] + \
                 [w for u in date_updates for w in u["writes"]]
    groups = defaultdict(list)
    for d in decisions:
        groups[d.outcome].append(d.summary())
    store["excluded"] = dict(sorted(store["excluded"].items()))
    store["unmatched_by_reason"] = dict(Counter(e["reason"] for e in store["unmatched"]).most_common())
    return {"enabled": enabled, "master_rows": len(index.products),
            "official": {k: groups.get(k, []) for k in
                         ("existing", "auto_register", "needs_review", "excluded", "not_listed",
                          "duplicate")},
            "store": store, "master_appends": master_appends, "alias_updates": updates,
            "date_updates": date_updates, "date_conflicts": date_conflicts,
            "review_rows": review, "writes": writes}


def apply_in_memory(master_rows: list[list], result: dict) -> list[list]:
    """The 商品マスタ rows after ``result`` (tests / what-if only; no sheet I/O)."""
    rows = [list(r) for r in master_rows]
    cols = header_index(rows[0], MASTER_COLUMNS)
    by_row = {u["row_number"]: u for u in result["alias_updates"]}
    for n, row in enumerate(rows[1:], start=2):
        if n in by_row:
            row[cols["aliases"]] = by_row[n]["after"]
    for u in result.get("date_updates", []):
        row = rows[u["row_number"] - 1]
        row[cols["release_date"]] = u["writes"][0]["values"][0][0]
        row[cols["notes"]] = u["writes"][1]["values"][0][0]
    last = MasterIndex(rows).last_row
    rows = rows[:last]
    rows += [list(a["values"]) for a in result["master_appends"]]
    return rows


# --- CLI: in-memory run against saved files (no network, no sheet) -----------------
def read_master_files(paths) -> list[list]:
    """master.json (list of rows) and/or 商品マスタ-format CSVs, header once."""
    rows: list[list] = []
    for path in paths:
        path = Path(path)
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            data = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"), newline="")))
            data = [r for r in data if any(c.strip() for c in r)]
        if not data:
            continue
        if data[0] != MASTER_HEADERS and data[0][:len(MASTER_HEADERS)] != MASTER_HEADERS:
            raise ValueError(f"{path.name}: not 商品マスタ headings")
        rows = rows or [data[0]]
        rows += data[1:]
    return rows


def read_listings(path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "stores" in data:
        return [l for store in data["stores"].values() for l in store.get("listings", [])]
    return list(data)


def read_official(path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("records") or data.get("products") or []
    return list(data)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="商品マスタ自動登録の計画（読み取りのみ）")
    parser.add_argument("--master", nargs="+", required=True)
    parser.add_argument("--collected", nargs="*", default=[])
    parser.add_argument("--official", nargs="*", default=[])
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    master = read_master_files(args.master)
    listings = [l for p in args.collected for l in read_listings(p)]
    official = [r for p in args.official for r in read_official(p)]
    result = plan(master, official_records=official, listings=listings, enabled=False)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str),
                                   encoding="utf-8")
    with (out / "review_rows.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, REVIEW_HEADERS)
        w.writeheader()
        w.writerows(result["review_rows"])
    print(json.dumps({"master_rows": result["master_rows"],
                      "official": {k: len(v) for k, v in result["official"].items()},
                      "store_listings": result["store"]["listings"],
                      "store_matched": result["store"]["matched"],
                      "store_unmatched": len(result["store"]["unmatched"]),
                      "unmatched_by_reason": result["store"]["unmatched_by_reason"],
                      "appends": len(result["master_appends"]),
                      "alias_updates": len(result["alias_updates"])},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
