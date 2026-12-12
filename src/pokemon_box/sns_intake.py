"""Semi-automatic intake of buyback prices that a store posts only on SNS.

メゾン・番長・だるま長野 publish prices only in X posts (text or image),
which may not be fetched automatically (x.com robots.txt / terms).  A person
copies a post's text (or an OCR draft of a price image) and this module turns
it into reviewable rows; nothing here touches the network.

Rules (see docs/sns_intake_2026-12-12.md):
* The published price text is kept unchanged in ``raw_price``.
* シュリンクあり／なし is set only from words written in the post (on the
  line itself or in a heading above it).  「BOX/未開封商品」 and the like are
  kept as the published condition but never mapped to a price group.
* Only the newest post counts: a later full price list supersedes every
  earlier listing of that store, a later single-item post (e.g. a price
  change) supersedes that item, and anything older than ``max_age`` expires.
* A PriceRecord (the format every collector returns) is made only for a
  confirmed, current, explicitly-conditioned, matched listing that is not
  marked as stopped.  OCR drafts are never confirmed automatically.
"""

import argparse
import csv
import re
import sys
import unicodedata
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .export import _master_lookup
from .models import FetchStatus, PriceRecord, make_record
from .normalize import loose_match_key, normalize_name
from .sheet_schema import MASTER_COLUMNS, header_index

# 確認状態
PENDING = "要確認"
CONFIRMED = "確認済み"
REJECTED = "除外"
SUPERSEDED = "旧投稿（無効）"
EXPIRED = "期限切れ"
REVIEW_STATES = (PENDING, CONFIRMED, REJECTED, SUPERSEDED, EXPIRED)
# 照合結果
MATCHED, UNMATCHED, AMBIGUOUS = "照合済み", "未照合（商品マスタ候補）", "曖昧（要確認）"
# 店頭・郵送
STORE, MAIL, BOTH, UNKNOWN = "店頭", "郵送", "店頭・郵送", "不明"

SEALED, UNSEALED = "シュリンクあり", "シュリンクなし"
_SEALED = re.compile(r"シュリンク(?:あり|有り?|付き?)|シュリ(?:あり|有り?|付き?)")
_UNSEALED = re.compile(r"シュリンク(?:なし|無し?)|シュリ(?:なし|無し?)|ノーシュリ")
_STOPPED = re.compile(r"買取(?:停止|中止)|停止中|募集終了|受付終了|買取終了(?!する)|一時停止")
_LIMITED = re.compile(r"数量限定|規定数|上限に達|数量に達|なくなり次第|限定\d+")
_STORE_ONLY = re.compile(r"店頭(?:限定|のみ|買取のみ)")
_MAIL = re.compile(r"郵送")
_SENTENCE = re.compile(r"変更|只今|より|となります|になります")
# A price must carry ¥ or 円 so that "151" or "9種" is never read as a price.
_PRICE = re.compile(r"(?P<price>(?:[¥￥]\s*)?[0-9０-９][0-9０-９,，]*\s*円|[¥￥]\s*[0-9０-９][0-9０-９,，]*)"
                    r"\s*(?:[（(][^）)]*[）)])?\s*$")
_LEAD = re.compile(r"^[^\w\[\(（「『【]+")
_TRAIL = re.compile(r"[^\w\]\)）」』】]+$")
_CHANGE = re.compile(r"(?P<price>(?:[¥￥]\s*)?[0-9０-９][0-9０-９,，]*\s*円)\s*に変更")
_FLAG_PAREN = re.compile(r"[（(【][^）)】]*(?:停止|終了|限定|店頭|郵送)[^）)】]*[）)】]")
_HEADING_HINT = re.compile(r"買取|未開封|BOX|ボックス|シュリ|美品", re.I)
FULL_LIST_MIN = 5  # a post with this many priced lines is a full price list


@dataclass(frozen=True)
class SnsListing:
    shop_id: str
    raw_name: str             # 元の商品名 (decoration removed, words unchanged)
    raw_price: str            # 掲載原価格 exactly as posted
    raw_condition: str        # 掲載状態 as written (line or heading); "" if none
    condition_basis: str      # where raw_condition came from
    posted_at: datetime       # 投稿日時
    fetched_at: datetime      # 取得日時 (when the text was taken in)
    post_url: str             # 投稿URL
    stopped: bool = False     # 買取停止・募集終了
    limited: bool = False     # 数量限定
    channel: str = UNKNOWN    # 店頭・郵送
    match: str = ""           # 照合結果
    product_name: str = ""    # canonical master name when matched
    review: str = PENDING     # 確認状態
    note: str = ""
    source: str = "本文"       # 本文 / 画像OCR / 手入力

    @property
    def price(self) -> int | None:
        digits = re.sub(r"\D", "", unicodedata.normalize("NFKC", self.raw_price))
        return int(digits) if digits else None

    @property
    def explicit_condition(self) -> str:
        label = unicodedata.normalize("NFKC", self.raw_condition)
        if _UNSEALED.search(label):
            return UNSEALED
        if _SEALED.search(label):
            return SEALED
        return ""


def _clean_name(text: str) -> str:
    return _TRAIL.sub("", _LEAD.sub("", text)).strip().replace("　", " ")


def parse_post_text(text: str, *, shop_id: str, post_url: str, posted_at: datetime,
                    fetched_at: datetime, source: str = "本文") -> list[SnsListing]:
    """Every priced line of one post, with post-level flags applied."""
    flat = unicodedata.normalize("NFKC", text)
    limited = bool(_LIMITED.search(flat))
    channel = (STORE if _STORE_ONLY.search(flat) or ("店頭" in flat and not _MAIL.search(flat))
               else BOTH if _MAIL.search(flat) and "店頭" in flat
               else MAIL if _MAIL.search(flat) else UNKNOWN)
    heading, heading_basis = "", ""
    previous = ""  # last unpriced line, for 「商品名 状態」+「…円に変更」 posts
    out = []
    for line in text.replace("\\n", "\n").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        norm = unicodedata.normalize("NFKC", stripped)
        found = _PRICE.search(stripped) or _CHANGE.search(stripped)
        if not found:
            if _HEADING_HINT.search(norm) and len(norm) <= 40 and not norm.startswith("#"):
                heading = _clean_name(stripped)
                heading_basis = f"見出し「{heading}」"
            previous = stripped
            continue
        head = stripped[:found.start()]
        notes = []
        if _SENTENCE.search(unicodedata.normalize("NFKC", head)) and previous:
            head = previous
            notes.append(f"価格は次行「{_clean_name(stripped)}」から")
        state_line = unicodedata.normalize("NFKC", head)
        if _SEALED.search(state_line) or _UNSEALED.search(state_line):
            label = UNSEALED if _UNSEALED.search(state_line) else SEALED
            condition, basis = label, "行内の記載"
            head = _UNSEALED.sub(" ", _SEALED.sub(" ", state_line))
        else:
            condition, basis = heading, heading_basis
        name = _clean_name(_FLAG_PAREN.sub(" ", head))
        if not name:
            continue
        line_channel = (STORE if "店頭" in norm else MAIL if "郵送" in norm else channel)
        out.append(SnsListing(shop_id, name, found.group("price").strip(), condition,
                              basis, posted_at, fetched_at, post_url,
                              stopped=bool(_STOPPED.search(norm)), limited=limited,
                              channel=line_channel, note="; ".join(notes), source=source))
        previous = ""
    return out


def match_listings(listings: list[SnsListing], master_rows: list[list[object]],
                   game_type: str = "pokemon", product_type: str = "box") -> list[SnsListing]:
    """Name/alias first, then a unique match key; never a guess between two."""
    indexes = header_index(master_rows[0], MASTER_COLUMNS)
    by_id, by_name, by_key = _master_lookup(master_rows, indexes)
    out = []
    for item in listings:
        ids = by_name.get((game_type, product_type, normalize_name(item.raw_name)), set())
        if not ids:
            ids = by_key.get((game_type, product_type, loose_match_key(item.raw_name)), set())
        if len(ids) == 1:
            pid = next(iter(ids))
            out.append(replace(item, match=MATCHED,
                               product_name=by_id[pid][indexes["normalized_name"]]))
        else:
            out.append(replace(item, match=AMBIGUOUS if ids else UNMATCHED, product_name=""))
    return out


def _key(item: SnsListing) -> tuple:
    return (item.shop_id, item.product_name or normalize_name(item.raw_name),
            item.explicit_condition or normalize_name(item.raw_condition))


def resolve_current(listings: list[SnsListing], now: datetime,
                    max_age: timedelta = timedelta(hours=24)) -> list[SnsListing]:
    """Mark listings that are no longer the store's current price.

    * older than ``max_age``                         -> 期限切れ
    * posted before the store's newest full list     -> 旧投稿（無効）
    * a newer listing of the same product/condition  -> 旧投稿（無効）
    """
    per_post: dict[tuple, int] = {}
    for item in listings:
        per_post[(item.shop_id, item.post_url, item.posted_at)] = \
            per_post.get((item.shop_id, item.post_url, item.posted_at), 0) + 1
    newest_full: dict[str, datetime] = {}
    for (shop, _, posted), n in per_post.items():
        if n >= FULL_LIST_MIN and posted > newest_full.get(shop, datetime.min.replace(tzinfo=posted.tzinfo)):
            newest_full[shop] = posted
    newest: dict[tuple, datetime] = {}
    for item in listings:
        key = _key(item)
        if item.posted_at > newest.get(key, item.posted_at - timedelta(seconds=1)):
            newest[key] = item.posted_at
    out = []
    for item in listings:
        if item.review == REJECTED:
            out.append(item)
        elif now - item.posted_at > max_age:
            out.append(replace(item, review=EXPIRED))
        elif (item.posted_at < newest_full.get(item.shop_id, item.posted_at)
              or item.posted_at < newest[_key(item)]):
            out.append(replace(item, review=SUPERSEDED))
        else:
            out.append(item)
    return out


def auto_confirm(listings: list[SnsListing]) -> list[SnsListing]:
    """Confirm text listings that need no judgement; OCR drafts stay 要確認."""
    return [replace(item, review=CONFIRMED)
            if (item.review == PENDING and item.source == "本文" and item.match == MATCHED
                and item.explicit_condition and not item.stopped and item.price)
            else item for item in listings]


def to_price_records(listings: list[SnsListing]) -> list[PriceRecord]:
    """PriceRecords for confirmed, current, explicitly-conditioned listings only."""
    records = []
    for item in listings:
        if (item.review != CONFIRMED or item.match != MATCHED or item.stopped
                or not item.explicit_condition or item.price is None):
            continue
        records.append(make_record(
            shop_id=item.shop_id, raw_name=item.raw_name, product_name=item.product_name,
            game_type="pokemon", product_type="box", raw_condition=item.explicit_condition,
            price=item.price, fetched_at=item.fetched_at, source_url=item.post_url,
            status=FetchStatus.SUCCESS))
    return records


def why_not_compared(item: SnsListing) -> str:
    if item.review in (SUPERSEDED, EXPIRED, REJECTED):
        return item.review
    if item.stopped:
        return "買取停止・募集終了"
    if item.match != MATCHED:
        return item.match or "未照合"
    if not item.explicit_condition:
        return "掲載状態にシュリンク有無の記載なし（推測で分類しない）"
    if item.review != CONFIRMED:
        return "未確認"
    return ""


REVIEW_COLUMNS = (("shop_id", "店舗"), ("raw_name", "元の商品名"), ("raw_price", "掲載原価格"),
                  ("raw_condition", "掲載状態"), ("condition_basis", "状態の根拠"),
                  ("posted_at", "投稿日時"), ("fetched_at", "取得日時"), ("post_url", "投稿URL"),
                  ("stopped", "買取停止・募集終了"), ("limited", "数量限定"),
                  ("channel", "店頭・郵送"), ("match", "照合結果"),
                  ("product_name", "照合した商品"), ("review", "確認状態"),
                  ("source", "取込方法"), ("note", "備考"), ("excluded", "比較対象外の理由"))


def write_review_csv(path: Path, listings: list[SnsListing]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([title for _, title in REVIEW_COLUMNS])
        for item in listings:
            row = {f.name: getattr(item, f.name) for f in fields(item)}
            row["excluded"] = why_not_compared(item)
            writer.writerow([_cell(row[key]) for key, _ in REVIEW_COLUMNS])
    return path


def _cell(value) -> str:
    if isinstance(value, bool):
        return "はい" if value else ""
    if isinstance(value, datetime):
        return value.isoformat()
    return "" if value is None else str(value)


def read_review_csv(path: Path) -> list[SnsListing]:
    """Read a review CSV back after a person edited 確認状態 (and nothing else)."""
    titles = {title: key for key, title in REVIEW_COLUMNS}
    out = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            values = {titles[t]: v for t, v in row.items() if t in titles}
            values.pop("excluded", None)
            if values["review"] not in REVIEW_STATES:
                raise ValueError(f"unknown 確認状態: {values['review']!r}")
            for key in ("posted_at", "fetched_at"):
                values[key] = datetime.fromisoformat(values[key])
            for key in ("stopped", "limited"):
                values[key] = values[key] == "はい"
            out.append(SnsListing(**values))
    return out


def main(argv: list[str] | None = None) -> int:
    """Local, read-only: post text file -> review CSV (no network, no Sheets)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("text", type=Path, help="投稿本文をそのまま保存したテキストファイル")
    parser.add_argument("--shop", required=True)
    parser.add_argument("--post-url", required=True)
    parser.add_argument("--posted-at", required=True, help="ISO 8601 (例 2026-12-11T12:51+09:00)")
    parser.add_argument("--master-csv", type=Path, help="商品マスタをCSVで書き出したもの")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    listings = parse_post_text(args.text.read_text(encoding="utf-8"), shop_id=args.shop,
                               post_url=args.post_url,
                               posted_at=datetime.fromisoformat(args.posted_at), fetched_at=now)
    if args.master_csv:
        with args.master_csv.open(encoding="utf-8-sig", newline="") as stream:
            listings = match_listings(listings, list(csv.reader(stream)))
    listings = auto_confirm(resolve_current(listings, now))
    write_review_csv(args.out, listings)
    print(f"{len(listings)} rows -> {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
