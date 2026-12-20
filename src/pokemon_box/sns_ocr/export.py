"""承認済み SNS 観測 → 既存の共通形式（PriceRecord・原データ行・価格履歴行）への出力経路。

ローカル専用。スプレッドシート・ネットワークには一切触れない（書き出しはローカルの CSV のみ）。

出力の規則
----------
* 出力するのは ``review == Review.AUTO``（全ての安全確認を通過した自動採用、または確認画面で
  承認された観測）で、商品ID・商品名・価格・状態（unknown 以外）があり、``availability`` が
  available のものだけ。未承認・状態不明・条件不明は出力しない（``skipped`` に理由つき）。
* 商品状態は既存の ``make_record``（``normalize_condition``・``output_group``）を通して決める。
  掲載状態（raw_condition）は既存の比較列に合う表記に置き換える（下表）。

  ============================  ===================  ==================  =========
  ゲーム/区分・状態              価格区分              raw_condition        価格列
  ============================  ===================  ==================  =========
  pokemon/box sealed            normal・pickup       シュリンクあり        第1
  pokemon/box unsealed          normal・pickup       シュリンクなし        第2
  pokemon/box unopened          ―                    （出力しない：シュリンク有無が不明）
  one_piece/box unopened        normal・pickup       テープ付き ※1        第1
  one_piece/box tape_cut        normal・pickup       テープカット          第2
  */special_set unopened        normal・pickup       未開封                第1
  任意                          store_only（店頭限定） 店頭限定（…）※2       なし（履歴のみ）
  任意                          carton（カートン）     カートン（…）※2       なし（履歴のみ）
  ============================  ===================  ==================  =========

  ※1 根拠（raw_condition・conditions_note に「テープ付」「テープ未カット」「テープ未切断」）が
  ある場合だけ。「未開封」だけではテープの有無が分からないため出力しない（既存の規則と同じ）。
  ※2 ``normalize_condition`` が unknown を返す表記にしてあるので ``output_group`` は None になり、
  既存の比較（最高値）には入らない。通常価格と混ぜない。

* 商品名は商品マスタの正規化名。既存の比較は ``export.product_id(game, kind, 正規化名)`` を商品ID
  とするので、観測の ``product_id`` がこれと一致することを確認する（一致しなければ出力しない）。
  ``master_names``（商品ID → 正規化名）を渡せば、それを正とする。商品マスタの表示名（商品名）は
  正規化名と違うことがある（例 表示「MEGAドリームex」・正規化名「メガドリームex」、ワンピースの
  「ROMANCE DAWN【OP-01】」・正規化名「op-01」）。表示名から商品IDを作り直すと一致しないので、
  ``master_names_from_rows``（シートの行。正規化名の列）または ``master_names_from_lookup``
  （master_lookup.csv。商品名・別名・【型番】のうち商品IDに一致する名前）で正規化名を得る。
* 対象外（認識辞書の excluded。例 メゾンの9種まとめ）と照合された観測は出力しない。
* 取得日時（fetched_at）は投稿日時（``posted_at``、時差なしは JST とみなす）。無ければ
  POP 記載日（``pop_date``）の 00:00 JST とする（時刻が無いので、有効期限が長くならない側に倒す）。
* 取得元URL は投稿URL。無ければ ``sns-pop:<image_id>#<slot>``。
* SNS 価格の有効期限 ``SNS_TTL`` = 24時間。期限切れは履歴に残すが、現在価格（current）には入れない。
* current は 店舗×商品×価格列 ごとに1件。複数あれば最も新しいもの（最高値ではない）。
  同じ日時に違う価格があれば、どちらも current に入れない（確認待ち）。
* 中央値は計算しない（廃止済み）。
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from collectors.common import (CARTON, MAX_PRICE, ONE_PIECE_BOX, SPECIAL_SET, TARGET_BOX,
                               RawListing)

from ..export import product_id as master_product_id
from ..models import Condition, FetchStatus, PriceRecord, make_record
from ..normalize import normalize_name
from ..raw_export import RAW_COLUMNS, _listing_row
from ..sheet_schema import MASTER_COLUMNS, header_index
from ..shops import SHOP_BY_ID
from .models import Availability, PriceKind, Review, SnsObservation
from .stores.maison import STOREFRONT_TITLE, storefront_as_normal

JST = timezone(timedelta(hours=9))
SNS_TTL = timedelta(hours=24)
POP_DATE_TIME = time(0, 0)           # POP 記載日だけのときは 00:00 JST から数える（期限を延ばさない）
FUTURE_TOLERANCE = timedelta(hours=1)
COMPARABLE_KINDS = (PriceKind.NORMAL, PriceKind.PICKUP)

# 既存の比較列に合う掲載状態の表記（normalize_condition で検証済み。tests/test_sns_export.py）
_LABELS = {
    ("pokemon", "box", Condition.SEALED): "シュリンクあり",
    ("pokemon", "box", Condition.UNSEALED): "シュリンクなし",
    ("one_piece", "box", Condition.UNOPENED): "テープ付き",
    ("one_piece", "box", Condition.TAPE_CUT): "テープカット",
    ("pokemon", "special_set", Condition.UNOPENED): "未開封",
    ("one_piece", "special_set", Condition.UNOPENED): "未開封",
}
_TAPE_EVIDENCE = ("テープ付", "テープ未カット", "テープ未切断")
_CONDITION_JA = {"sealed": "シュリンクあり", "unsealed": "シュリンクなし", "unopened": "未開封",
                 "tape_cut": "テープカット", "opened": "開封済み"}
# 比較しない価格区分の掲載状態（normalize_condition → unknown → 価格列なし）
_NOT_COMPARED_PREFIX = {PriceKind.STORE_ONLY: "店頭限定", PriceKind.CARTON: "カートン"}

# 理由（skipped）
NOT_APPROVED = "未承認（確認待ち・不採用）"
NO_PRODUCT = "商品ID・商品名が未確定"
ID_MISMATCH = "商品IDと商品マスタの商品名が一致しない"
NO_PRICE = "価格なし・買取停止・判定不能"
UNKNOWN_CONDITION = "商品状態が不明（推測で分類しない）"
NO_GROUP = "比較列のない状態"
NO_TAPE_EVIDENCE = "ワンピースBOXの未開封だがテープ有無の根拠がない"
NO_TIME = "投稿日時・POP記載日がない"
FUTURE = "日時が未来"
OVER_CAP = "安全上限以上の価格"
UNKNOWN_SHOP = "未登録の店舗"
UNSUPPORTED = "比較対象外の商品区分"
EXCLUDED_ITEM = "対象外の商品（認識辞書の対象外。商品マスタに追加しない）"
STORE_ONLY = "店頭限定価格（通常価格と混ぜない。履歴のみ）"
CARTON_KIND = "カートン価格（BOX価格と混ぜない。履歴のみ）"
EXPIRED = "期限切れ（24時間超。履歴のみ）"
SUPERSEDED = "より新しい承認済み価格あり（履歴のみ）"
CONFLICT = "同じ日時に異なる価格（確認待ち。履歴のみ）"


@dataclass(frozen=True)
class _Item:
    obs: SnsObservation
    record: PriceRecord


def fetched_at_of(obs: SnsObservation) -> datetime | None:
    """投稿日時（時差なしは JST）、無ければ POP 記載日の 00:00 JST。"""
    for text, is_date in ((obs.posted_at, False), (obs.pop_date, True)):
        text = (text or "").strip()
        if not text:
            continue
        try:
            if is_date:
                return datetime.combine(datetime.fromisoformat(text[:10]).date(),
                                        POP_DATE_TIME, JST)
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        return value if value.tzinfo is not None else value.replace(tzinfo=JST)
    return None


def source_url_of(obs: SnsObservation) -> str:
    return obs.source_url or f"sns-pop:{obs.image_id}#{obs.slot}"


def master_names_from_rows(master_rows: list[list[object]]) -> dict[str, str]:
    """商品マスタの行（見出し行つき）から 商品ID → 正規化名。"""
    ix = header_index(master_rows[0], MASTER_COLUMNS)
    out = {}
    for row in master_rows[1:]:
        row = list(row) + [""] * len(master_rows[0])
        if row[ix["product_id"]]:
            out[str(row[ix["product_id"]])] = str(row[ix["normalized_name"]])
    return out


_ALIAS_SPLIT = re.compile(r"[\n、,／/|｜]")
_CODE = re.compile(r"[【\[［]([^】\]］]+)[】\]］]")


def _name_candidates(row: dict) -> list[str]:
    """商品IDの元になった正規化名の候補（正規化名の列・商品名・別名・【型番】の順）。"""
    names = [row.get("正規化名") or "", row.get("商品名") or ""]
    names += [a.strip() for a in _ALIAS_SPLIT.split(row.get("別名・表記揺れ") or "") if a.strip()]
    names += [m.group(1) for n in list(names) for m in _CODE.finditer(n)]
    return [n for n in dict.fromkeys(normalize_name(n) for n in names) if n]


def resolve_master_name(row: dict) -> tuple[str, str]:
    """(正規化名, 一致した元：正規化名/商品名/別名/型番)。どれも商品IDに一致しなければ ("", "")。

    row は master_lookup.csv の1行（商品ID,商品名,別名・表記揺れ,ゲーム,区分[,正規化名]）。"""
    pid, game, kind = row.get("商品ID") or "", row.get("ゲーム") or "", row.get("区分") or ""
    display = normalize_name(row.get("商品名") or "")
    given = normalize_name(row.get("正規化名") or "")
    for name in _name_candidates(row):
        if master_product_id(game, kind, name) == pid:
            if name == given:
                return name, "正規化名"
            if name == display:
                return name, "商品名"
            codes = {normalize_name(m.group(1)) for m in _CODE.finditer(row.get("商品名") or "")}
            return name, "型番" if name in codes else "別名"
    return "", ""


def master_names_from_lookup(path, unresolved: list | None = None,
                             sources: dict | None = None) -> dict[str, str]:
    """master_lookup.csv（または sheets 応答の JSON）から 商品ID → 正規化名。

    商品IDに一致する名前が無い商品は含めない（その商品の観測は ID_MISMATCH で出力しない）。
    unresolved に渡したリストへ (商品ID, 商品名) を追記、sources に 商品ID → 一致した元 を入れる。"""
    path = Path(path)
    if path.suffix == ".json":
        import json  # noqa: PLC0415
        return master_names_from_rows(json.loads(path.read_text(encoding="utf-8"))["values"])
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    out = {}
    for row in rows:
        pid = row.get("商品ID") or ""
        if not pid:
            continue
        name, source = resolve_master_name(row)
        if name:
            out[pid] = name
            if sources is not None:
                sources[pid] = source
        elif unresolved is not None:
            unresolved.append((pid, row.get("商品名") or ""))
    return out


def _raw_condition(obs: SnsObservation, game: str, kind: str) -> tuple[str, str]:
    """(既存の比較列に合う掲載状態, 出力しない理由)。"""
    if obs.condition == Condition.UNKNOWN:
        return "", UNKNOWN_CONDITION
    if obs.price_kind in _NOT_COMPARED_PREFIX:
        state = _CONDITION_JA.get(str(obs.condition), str(obs.condition))
        return f"{_NOT_COMPARED_PREFIX[obs.price_kind]}（{state}）", ""
    label = _LABELS.get((game, kind, obs.condition))
    if label is None:
        return "", NO_GROUP
    if label == "テープ付き":
        evidence = normalize_name(f"{obs.raw_condition} {obs.conditions_note}")
        if not any(normalize_name(t) in evidence for t in _TAPE_EVIDENCE):
            return "", NO_TAPE_EVIDENCE
    return label, ""


def _record(obs: SnsObservation, master_names: dict[str, str] | None,
            now: datetime) -> tuple[PriceRecord | None, str]:
    if obs.review != Review.AUTO:
        return None, NOT_APPROVED
    if obs.match_method == "excluded":
        return None, EXCLUDED_ITEM
    if obs.shop_id not in SHOP_BY_ID:
        return None, UNKNOWN_SHOP
    if not obs.product_id or not obs.product_name:
        return None, NO_PRODUCT
    if obs.availability != Availability.AVAILABLE or type(obs.price) is not int or obs.price <= 0:
        return None, NO_PRICE
    if obs.price >= MAX_PRICE:
        return None, OVER_CAP
    game = obs.game_type
    # カートンは BOX 列の対象外として、同じ商品区分（BOX）の履歴にだけ残す。
    kind = "box" if obs.price_kind == PriceKind.CARTON or obs.product_type == "carton" \
        else obs.product_type
    if (game, kind) not in {(g, k) for g, k, _ in _LABELS}:
        return None, UNSUPPORTED
    if obs.product_type == "carton" and obs.price_kind != PriceKind.CARTON:
        return None, CARTON_KIND  # 区分の食い違いは比較しない
    raw_condition, reason = _raw_condition(obs, game, kind)
    if reason:
        return None, reason
    name = (master_names or {}).get(obs.product_id) or normalize_name(obs.product_name)
    if master_product_id(game, kind, name) != obs.product_id and obs.price_kind != PriceKind.CARTON:
        return None, ID_MISMATCH
    fetched = fetched_at_of(obs)
    if fetched is None:
        return None, NO_TIME
    if fetched > now + FUTURE_TOLERANCE:
        return None, FUTURE
    record = make_record(shop_id=obs.shop_id, raw_name=obs.raw_name or obs.product_name,
                         product_name=name, game_type=game, product_type=kind,
                         raw_condition=raw_condition, price=obs.price, fetched_at=fetched,
                         source_url=source_url_of(obs), status=FetchStatus.SUCCESS)
    if obs.price_kind in COMPARABLE_KINDS and record.price_group is None:
        return None, NO_GROUP  # 表に無い組み合わせ（安全側）
    if obs.price_kind not in COMPARABLE_KINDS and record.price_group is not None:
        raise AssertionError("店頭限定・カートンが比較列に入る表記になっている")
    return record, ""


def _storefront_effective(obs: SnsObservation, storefront_on: bool) -> SnsObservation:
    """メゾン『店頭買取価格表』を切替 ON のときだけ通常価格として比較に含める。

    切替 ON で読み取った行（price_kind=NORMAL・conditions_note=店頭買取価格表）は、切替を OFF に
    戻した後は従来どおり店頭限定（比較外・履歴のみ）として扱う。他店舗・他の区分は変えない。"""
    if (not storefront_on and obs.shop_id == "maison" and obs.price_kind == PriceKind.NORMAL
            and obs.conditions_note == STOREFRONT_TITLE):
        return replace(obs, price_kind=PriceKind.STORE_ONLY)
    return obs


def to_price_records(approved: list[SnsObservation], *, now: datetime,
                     master_names: dict[str, str] | None = None
                     ) -> tuple[list[PriceRecord], list[PriceRecord], list[tuple]]:
    """(current, history, skipped)。

    current: 現在価格の比較に使う PriceRecord（店舗×商品×価格列ごとに最新1件、24時間以内）。
    history: 承認済みで記録に値する全ての PriceRecord（current を含む。期限切れ・旧価格・
    店頭限定・カートンも残す）。skipped: current に入らなかった観測と理由。
    """
    if now.tzinfo is None:
        raise ValueError("now needs a timezone")
    history: list[PriceRecord] = []
    skipped: list[tuple] = []
    slots: dict[tuple, list[_Item]] = {}
    storefront_on = storefront_as_normal()
    for obs in approved:
        effective = _storefront_effective(obs, storefront_on)   # skipped には元の観測を残す
        record, reason = _record(effective, master_names, now)
        if record is None:
            skipped.append((obs, reason))
            continue
        history.append(record)
        if effective.price_kind == PriceKind.STORE_ONLY:
            skipped.append((obs, STORE_ONLY))
            continue
        if obs.price_kind == PriceKind.CARTON:
            skipped.append((obs, CARTON_KIND))
            continue
        key = (record.shop_id, record.game_type, record.product_type, record.product_name,
               record.price_group)
        slots.setdefault(key, []).append(_Item(obs, record))
    current: list[PriceRecord] = []
    for items in slots.values():
        newest = max(i.record.fetched_at for i in items)
        latest = [i for i in items if i.record.fetched_at == newest]
        older = [i for i in items if i.record.fetched_at != newest]
        skipped += [(i.obs, SUPERSEDED) for i in older]
        if len({i.record.price for i in latest}) > 1:
            skipped += [(i.obs, CONFLICT) for i in latest]
            continue
        chosen, duplicates = latest[0], latest[1:]
        skipped += [(i.obs, SUPERSEDED) for i in duplicates]
        if now - chosen.record.fetched_at > SNS_TTL:
            skipped.append((chosen.obs, EXPIRED))
            continue
        current.append(chosen.record)
    current.sort(key=lambda r: (r.shop_id, r.product_name, r.price_group or ""))
    return current, history, skipped


def is_current(record: PriceRecord, now: datetime) -> bool:
    """24時間以内か（期限切れは現在価格の比較対象外）。"""
    return now - record.fetched_at <= SNS_TTL


# --- 既存の原データ・価格履歴の行形式 ------------------------------------------------
def category_of(record: PriceRecord) -> str:
    """原データ・価格履歴の商品種別（collectors.common の分類）。"""
    if record.raw_condition.startswith(_NOT_COMPARED_PREFIX[PriceKind.CARTON]):
        return CARTON
    if record.product_type == "special_set":
        return SPECIAL_SET
    return ONE_PIECE_BOX if record.game_type == "one_piece" else TARGET_BOX


def raw_listings(records: list[PriceRecord]) -> list[RawListing]:
    """既存の RawListing（原データ・価格履歴の入力形式）に変換する。"""
    out = []
    for r in records:
        note = "" if r.price_group is not None else "比較対象外の商品状態（SNS: 店頭限定・カートン）"
        out.append(RawListing(r.shop_id, r.raw_name, r.price, r.raw_condition, r.source_url,
                              r.fetched_at, category_of(r), r.product_name, r.condition.value,
                              r.price_group.value if r.price_group else "", r.status.value, note))
    return out


MATCH_LABEL = "SNS承認済み（商品ID確定）"


def resolution_entries(history_records: list[PriceRecord], current: list[PriceRecord]) -> list[dict]:
    """価格履歴（history.build）に渡す照合結果。current に入ったものだけ比較対象 1。"""
    compared = {id(r) for r in current}
    out = []
    for r in history_records:
        label = SHOP_BY_ID[r.shop_id].label
        is_compared = id(r) in compared
        in_scope = r.price_group is not None
        out.append({"shop_id": r.shop_id, "shop": label, "raw_name": r.raw_name,
                    "product_name": r.product_name, "raw_price": r.price,
                    "raw_condition": r.raw_condition, "condition": r.condition.value,
                    "price_group": r.price_group.value if r.price_group else "",
                    "source_url": r.source_url, "fetched_at": r.fetched_at.isoformat(),
                    "status": r.status.value,
                    "product_id": (master_product_id(r.game_type, r.product_type, r.product_name)
                                   if in_scope else ""),
                    "match": MATCH_LABEL if in_scope else "対象外",
                    "compared": is_compared and in_scope,
                    "reason": "" if is_compared else "SNS: 期限切れ・旧価格・比較対象外"})
    return out


def history_rows(history_records: list[PriceRecord], current: list[PriceRecord], *,
                 run: dict) -> tuple[list[dict], list[dict]]:
    """既存の価格履歴の行（観測・実行記録）をメモリ上で作る（追記はしない）。"""
    from .. import history
    stores = []
    for shop_id in dict.fromkeys(r.shop_id for r in history_records):
        mine = [r for r in history_records if r.shop_id == shop_id]
        stores.append({"shop_id": shop_id, "label": SHOP_BY_ID[shop_id].label,
                       "enabled": None, "state": "success", "detail": "SNS承認済みデータ",
                       "warnings": [], "failures": {}, "listings": raw_listings(mine),
                       "fetched_at": max(r.fetched_at for r in mine).isoformat()})
    return history.build(run, stores, resolution_entries(history_records, current))


def _csv_safe(value):
    """= + - @ で始まる文字列は先頭に ' を付ける（表計算ソフトでの数式実行を防ぐ）。数値はそのまま。"""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def write_csv(records: list[PriceRecord], path: Path) -> Path:
    """既存の原データ形式（raw_export.RAW_COLUMNS、UTF-8 BOM）でローカルに書く。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([title for _, title in RAW_COLUMNS])
        for listing in raw_listings(records):
            row = _listing_row(listing)
            writer.writerow([_csv_safe("" if row.get(k) is None else row.get(k)) for k, _ in RAW_COLUMNS])
    return path


def shop_runs(current: list[PriceRecord], enabled: dict[str, bool]):
    """取得ON の SNS 店舗だけ、既存の publish_prices に渡す ShopRun にする（OFF は渡さない）。"""
    from ..export import ShopRun
    runs = []
    for shop_id in dict.fromkeys(r.shop_id for r in current):
        if enabled.get(shop_id):
            runs.append(ShopRun(shop_id, [r for r in current if r.shop_id == shop_id]))
    return runs


def _superseded_images(data_dir: Path) -> set:
    import json  # noqa: PLC0415
    path = Path(data_dir) / "sources.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        return set()
    current = {rec.get("sha256", "")[:16] for rec in manifest.values() if isinstance(rec, dict)}
    old = {sha[:16] for rec in manifest.values() if isinstance(rec, dict)
           for sha in rec.get("previous_sha256") or []}
    return old - current


def load_approved(data_dir: Path, *, run: str = "latest") -> list[SnsObservation]:
    """出力の入力：確認画面で承認した観測（approved/*.jsonl。同じ確認IDは最後の行が有効、
    withdrawn はそれ以前の承認を取り消す）＋店舗ごとの最新の処理結果のうち自動採用された観測。

    承認した価格はその POP の観測にしか付いていない（新しい POP へ使い回さない）。さらに、
    同じ店舗・商品・状態・価格区分で、承認より新しい掲載（確認待ちを含む）が処理結果にあれば、
    その承認は現在価格の候補から外す（新しい掲載が優先。新しい方が確認待ちなら現在価格は空）。

    承認済みファイルに記録のある確認ID（承認・撤回・自動採用の取消／要再確認／対象外）の自動採用は
    使わない：担当者の最後の判定が優先し、取り消した自動採用価格は同じ画像（同じ sha → 同じ確認ID）を
    読み直しても復活しない。新しい画像（別の sha）の自動採用は別の確認IDなので使う。"""
    import json  # noqa: PLC0415
    from .engine import observation_from_dict  # noqa: PLC0415
    from .resolve import order  # noqa: PLC0415
    from .review import assign_ids  # noqa: PLC0415
    data_dir = Path(data_dir)
    decided: set[str] = set()       # 担当者の判定の記録がある確認ID
    latest: dict[str, dict | None] = {}
    for path in sorted((data_dir / "approved").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            decided.add(rec["review_id"])
            latest[rec["review_id"]] = None if rec.get("withdrawn") else rec
    approved = [observation_from_dict(rec.get("observation", rec)) for rec in latest.values() if rec is not None]
    # 同じ Drive ファイルの画像が差し替えられた（価格の訂正）：古い画像に付いた承認は現在価格に使わない
    superseded = _superseded_images(data_dir)
    approved = [o for o in approved if o.image_id not in superseded]
    # 店舗ごとの最新の処理結果（--stores で一部の店舗だけ処理しても、他店舗の結果を失わない）
    runs_dir = data_dir / "runs"
    run_dirs = sorted(p for p in runs_dir.iterdir() if (p / "observations.json").is_file()) \
        if runs_dir.is_dir() else []
    if run != "latest":
        run_dirs = [runs_dir / run]
    per_shop: dict[str, list[SnsObservation]] = {}
    for rd in run_dirs:
        found: dict[str, list[SnsObservation]] = {}
        for d in json.loads((rd / "observations.json").read_text(encoding="utf-8")):
            o = observation_from_dict(d)
            found.setdefault(o.shop_id, []).append(o)
        per_shop.update(found)
    seen = [o for obs in per_shop.values() for o in obs]

    def k(o):
        return (o.shop_id, o.product_id, str(o.condition), str(o.price_kind))

    newest: dict[tuple, str] = {}
    for o in seen:
        if o.product_id and o.review != Review.REJECTED:
            newest[k(o)] = max(newest.get(k(o), ("", "")), order(o))
    out = [a for a in approved if not (newest.get(k(a), ("", "")) > order(a))]
    approved_keys = {(o.image_id, o.slot, str(o.price_kind), str(o.condition)) for o in approved}
    out += [o for obs in per_shop.values() for rid, o in assign_ids(obs).items()
            if o.review == Review.AUTO and rid not in decided
            and (o.image_id, o.slot, str(o.price_kind), str(o.condition)) not in approved_keys]
    return out


def main(argv=None) -> int:
    """python -m pokemon_box.sns_ocr.export --data <データ> --out <CSV> [--master <商品マスタCSV>]
    承認済みだけを既存の原データ形式でローカルの CSV に書く（シートには書かない）。"""
    import argparse  # noqa: PLC0415
    ap = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.export")
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--run", default="latest")
    ap.add_argument("--master", type=Path, default=None,
                    help="商品マスタ（master_lookup.csv または sheets 応答の JSON）。表示名と正規化名が"
                         "違う商品（例 MEGAドリームex・ワンピース）の出力に必要")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    master_names = None
    if a.master:
        unresolved: list = []
        master_names = master_names_from_lookup(a.master, unresolved)
        print(f"商品マスタ {len(master_names)} 件の正規化名を確定／確定できない {len(unresolved)} 件")
        for pid, name in unresolved:
            print(f"  正規化名を確定できない（出力しない）: {pid} {name}")
    else:
        print("注意: --master なし。表示名と正規化名が違う商品は出力しない（商品IDの不一致）")
    current, history, skipped = to_price_records(load_approved(a.data, run=a.run), now=now,
                                                 master_names=master_names)
    write_csv(current, a.out)
    write_csv(history, a.out.with_name(a.out.stem + "_history.csv"))
    print(f"現在価格 {len(current)} 件 → {a.out}／履歴 {len(history)} 件／出力しない {len(skipped)} 件")
    reasons: dict[str, int] = {}
    for _, why in skipped:
        reasons[why] = reasons.get(why, 0) + 1
    for why, n in sorted(reasons.items(), key=lambda x: -x[1])[:10]:
        print(f"  {n:4d}  {why}")
    mismatched = sorted({(o.product_id, o.product_name) for o, why in skipped if why == ID_MISMATCH})
    for pid, name in mismatched:
        print(f"  商品IDの不一致: {pid} {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
