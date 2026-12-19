"""承認済み SNS 価格を比較シートの SNS 店舗列だけに反映する（WEB 取得とは別の軽い処理）。

既存の ``export.publish_prices`` は使わない。publish_prices は 7日前価格（全店舗）・更新日時・
商品名・発売日の書き込みと行の並べ替えまで行うため、SNS だけの実行で呼ぶと WEB 店舗の
7日前価格を消すなど、SNS 以外の列に触れてしまう。ここでは次の列だけを書く。

* SNS 店舗（shops.py で collector が None の店舗：メゾン・番長・だるま長野）の
  価格・取得日時・取得状態・取得元URL・掲載名・掲載状態・取得試行日時・異常理由
* 最高値（状態別。既存の ``compare_store_columns`` で再計算。中央値は計算しない）

当店買取の列（シート側の数式）・WEB 店舗の列・7日前価格・更新日時・行の位置・商品マスタ・
設定・ログには書かない（``update_store_rows=True`` のときだけ、設定・ログの SNS 店舗行の
最終更新日時・取得状態を既存の ``update_store_status`` で書く。基準ショップの鮮度判定用。
実機では承認が必要）。

反映の規則
----------
* 取得OFF（設定・ログの取得ON/OFF。設定異常も OFF 扱い）の店舗は書かない。ON/OFF は
  読むだけで変更しない。最高値の再計算では、OFF 店舗の success 価格を含めない
  （定期実行が「停止中」に変えるのと同じ結果）。
* 現在価格（24時間以内の承認済み・状態確定・商品ID確定・通常/ピックアップのみ。
  ``sns_ocr.export.to_price_records`` の current）だけを success で書く。
* 現在価格の無いセルに価格が残っていれば消す（期限切れ・取消・訂正・未承認・買取停止など）。
  状態は unlisted、異常理由に理由を書く。シートの数式（当店買取・基準ショップ・ランキング・
  価格内訳メモ）は「取得状態 = success かつ 異常理由が空」の価格だけを使うため、自動で外れる。
  価格は価格履歴に残る（現在価格と履歴は別）。
* 比較表に行の無い商品は行を追加しない（報告のみ。行の追加は定期実行の商品マスタ照合に任せる）。

``expire_only`` は取得日時が24時間を超えた SNS の success セルだけを消す（毎時の軽い処理用。
次の定期実行まで期限切れ価格が最高値・当店買取に残らないようにする）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

from ..export import (_append_updates, _whole, compare_store_columns,
                      product_id as master_product_id)
from ..models import FetchStatus, PriceRecord
from ..sheet_logging import read_layout, store_settings, update_store_status
from ..sheet_schema import SPECS, ComparisonSpec, header_index, shop_key
from ..sheets import get_many
from ..shops import SHOP_BY_ID, SHOP_FIELDS, SHOPS
from .export import SNS_TTL, history_rows, is_current

# SNS 店舗 = 公開 Web 価格表が無く、取得モジュールの無い店舗。
SNS_SHOP_IDS = tuple(s.shop_id for s in SHOPS if s.collector is None)

EXPIRED_ISSUE = "SNS価格の有効期限切れ（24時間超）。価格履歴には残る"
NO_CURRENT_ISSUE = "SNS: 現在価格なし（取消・訂正・未承認・買取停止など）。価格履歴には残る"


def _now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now needs a timezone")
    return now


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def _enabled(layout: dict) -> dict[str, bool]:
    out = {}
    for shop in SHOPS:
        try:
            out[shop.shop_id] = bool(store_settings(layout, shop.label)["enabled"])
        except ValueError:
            out[shop.shop_id] = False  # 設定異常は OFF と同じ（定期実行と同じ扱い）
    return out


def _spec_of(record: PriceRecord, specs) -> ComparisonSpec | None:
    for spec in specs:
        if (record.game_type, record.product_type) == (spec.game, spec.kind):
            return spec
    return None


def _prefix(record: PriceRecord) -> str | None:
    return record.price_group.value if record.price_group is not None else None


def allowed_keys(spec: ComparisonSpec) -> set[str]:
    """このモジュールが書いてよい比較シートの列（内部キー）。"""
    keys = {f"{p}_highest" for p in spec.prefixes}
    keys |= {shop_key(s, p, f) for s in SNS_SHOP_IDS for p in spec.prefixes for f in SHOP_FIELDS}
    return keys


def _highest(row: list, header: list, spec: ComparisonSpec, enabled: dict[str, bool],
             indexes: dict[str, int]) -> dict[str, object]:
    """既存の compare_store_columns。OFF 店舗の success はメモリ上だけ stale として除く。"""
    view = row[:]
    for shop in SHOPS:
        if enabled.get(shop.shop_id, False):
            continue
        for p in spec.prefixes:
            i = indexes[shop_key(shop.shop_id, p, "status")]
            if view[i] == FetchStatus.SUCCESS.value:
                view[i] = "stale"
    return compare_store_columns(view, header, spec.game, spec.kind, spec)


def _clear(row, indexes, shop, prefix, issue, at: datetime) -> None:
    row[indexes[shop_key(shop, prefix, "price")]] = ""
    row[indexes[shop_key(shop, prefix, "status")]] = "unlisted"
    row[indexes[shop_key(shop, prefix, "issue")]] = issue
    row[indexes[shop_key(shop, prefix, "attempted_at")]] = (
        at.astimezone(JST).isoformat(timespec="seconds") if at.tzinfo else at.isoformat())   # 日本時間で書く


def _plan(client, specs, enabled, decide) -> tuple[list[dict], dict, dict]:
    """全シートを1回で読み、``decide(spec, pid, row, indexes)`` で SNS セルを変え、
    最高値を再計算し、変わったセルだけの書き込み（SNS 列・最高値列のみ）を作る。"""
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    present = [spec for spec in specs if spec.sheet in tabs]  # 無いシート（追加カテゴリ未作成）は飛ばす
    if not present:
        return [], {}, {}
    grids = get_many(client, [_whole(tabs, s.sheet) for s in present])
    updates, expected, per_sheet = [], {}, {}
    for spec, rows in zip(present, grids):
        if not rows:
            continue
        header = rows[0]
        indexes = header_index(header, spec.columns)
        allowed = allowed_keys(spec)
        changed_cells = 0
        for row_number, raw in enumerate(rows[1:], start=2):
            before = (list(raw) + [""] * len(header))[:len(header)]
            pid = before[indexes["product_id"]]
            if not pid:
                continue
            after = before[:]
            decide(spec, pid, after, indexes)
            after_high = _highest(after, header, spec, enabled, indexes)
            for key, value in after_high.items():
                after[indexes[key]] = value
            changes = {k: after[i] for k, i in indexes.items() if after[i] != before[i]}
            if not changes:
                continue
            bad = set(changes) - allowed
            if bad:  # 設計上起こらない：SNS 列・最高値以外は書かない
                raise AssertionError(f"SNS publish would touch other columns: {sorted(bad)}")
            _append_updates(updates, spec.sheet, row_number, indexes, changes)
            expected[(spec.sheet, row_number, pid)] = {indexes[k]: v for k, v in changes.items()}
            changed_cells += len(changes)
        per_sheet[spec.sheet] = {"changed_cells": changed_cells}
    return updates, expected, per_sheet


def _write_and_verify(client, updates: list[dict], expected: dict) -> None:
    if not updates:
        return
    client.batch_update_values(updates)
    sheets = sorted({sheet for sheet, _, _ in expected})
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    after = dict(zip(sheets, get_many(client, [_whole(tabs, s) for s in sheets])))
    for (sheet, row_number, pid), cells in expected.items():
        row = after[sheet][row_number - 1] if row_number - 1 < len(after[sheet]) else []
        row = list(row) + [""] * (max(cells) + 1)
        if any(row[c] != v for c, v in cells.items()):
            raise RuntimeError(f"SNS publish readback failed: {sheet} row {row_number}")


def publish_sns(client, current: list[PriceRecord], history: list[PriceRecord] | None = None, *,
                now: datetime, specs: tuple = SPECS, run: dict | None = None,
                update_store_rows: bool = False) -> dict:
    """承認済み SNS 現在価格を SNS 店舗列にだけ反映する。

    ``current``/``history``: ``sns_ocr.export.to_price_records`` の結果。
    ``run``: 価格履歴の実行情報（与えれば history.build の行をメモリ上で作って返す。
    追記はしない）。戻り値はシートの値を含まない件数中心の報告。"""
    now = _now(now)
    layout = read_layout(client)
    enabled = _enabled(layout)
    report = {"written": {}, "cleared": {}, "off_skipped": {}, "expired_input": 0,
              "no_row": [], "no_sheet": [], "ambiguous": [], "rejected": [],
              "sheets": {}, "store_rows": []}
    # (sheet, pid, shop, prefix) -> record
    wanted: dict[tuple, PriceRecord] = {}
    dup: set[tuple] = set()
    for r in current:
        if r.shop_id not in SNS_SHOP_IDS:
            report["rejected"].append(f"{r.shop_id}: SNS店舗ではない")
            continue
        if r.status != FetchStatus.SUCCESS or r.price_group is None:
            report["rejected"].append(f"{SHOP_BY_ID[r.shop_id].label}: 比較対象外")
            continue
        if not is_current(r, now):
            report["expired_input"] += 1
            continue
        if not enabled.get(r.shop_id):
            label = SHOP_BY_ID[r.shop_id].label
            report["off_skipped"][label] = report["off_skipped"].get(label, 0) + 1
            continue
        spec = _spec_of(r, specs)
        prefix = _prefix(r)
        if spec is None or prefix not in spec.prefixes:
            report["no_sheet"].append(f"{r.game_type}/{r.product_type}")
            continue
        key = (spec.sheet, master_product_id(r.game_type, r.product_type, r.product_name),
               r.shop_id, prefix)
        if key in wanted:
            dup.add(key)
        wanted[key] = r
    for key in dup:  # 同じセルに2件：どちらも書かない（推測しない）
        wanted.pop(key, None)
        report["ambiguous"].append(f"{SHOP_BY_ID[key[2]].label}: 同一セルに複数の現在価格")
    seen: set[tuple] = set()
    on_sns = [s for s in SNS_SHOP_IDS if enabled.get(s)]

    def decide(spec, pid, row, ix):
        for shop in on_sns:
            label = SHOP_BY_ID[shop].label
            for prefix in spec.prefixes:
                key = (spec.sheet, pid, shop, prefix)
                rec = wanted.get(key)
                if rec is not None:
                    seen.add(key)
                    for field, value in (("price", rec.price),
                                         ("fetched_at", rec.fetched_at.isoformat()),
                                         ("status", FetchStatus.SUCCESS.value),
                                         ("source_url", rec.source_url),
                                         ("raw_name", rec.raw_name),
                                         ("raw_condition", rec.raw_condition),
                                         ("attempted_at", rec.fetched_at.isoformat()),
                                         ("issue", "")):
                        row[ix[shop_key(shop, prefix, field)]] = value
                    report["written"][label] = report["written"].get(label, 0) + 1
                elif row[ix[shop_key(shop, prefix, "price")]] not in (None, ""):
                    t = _parse_time(row[ix[shop_key(shop, prefix, "fetched_at")]])
                    issue = EXPIRED_ISSUE if t is None or now - t > SNS_TTL else NO_CURRENT_ISSUE
                    _clear(row, ix, shop, prefix, issue, now)
                    report["cleared"][label] = report["cleared"].get(label, 0) + 1

    updates, expected, per_sheet = _plan(client, specs, enabled, decide)
    report["no_row"] = sorted({f"{SHOP_BY_ID[k[2]].label}: {wanted[k].product_name}"
                               for k in wanted if k not in seen})
    _write_and_verify(client, updates, expected)
    report["sheets"] = per_sheet
    report["write_ranges"] = len(updates)
    if update_store_rows:
        # 基準ショップの鮮度判定（設定・ログの最終更新日時）用。SNS 店舗のうち ON で現在価格を
        # 書いた店舗だけ、最新の投稿日時を書く。ON/OFF・件数は書かない。
        for shop in on_sns:
            recs = [r for k, r in wanted.items() if k[2] == shop and k in seen]
            if not recs:
                continue
            settings = store_settings(layout, SHOP_BY_ID[shop].label)
            update_store_status(client, settings, {}, max(r.fetched_at for r in recs), "success")
            report["store_rows"].append(SHOP_BY_ID[shop].label)
    if run is not None and history:
        observations, runs = history_rows(history, current, run=run)
        report["history"] = {"observations": observations, "runs": runs}
    return report


def expire_only(client, now: datetime, *, specs: tuple = SPECS) -> dict:
    """取得日時が24時間を超えた SNS の success セルだけを消し、最高値を再計算する。

    ON/OFF に関係なく、期限切れ価格を現在価格から外すだけ（新しい価格は書かない）。
    取得日時が読めない success セルも安全側で期限切れとして扱う。"""
    now = _now(now)
    enabled = _enabled(read_layout(client))
    report = {"cleared": {}}

    def decide(spec, pid, row, ix):
        for shop in SNS_SHOP_IDS:
            for prefix in spec.prefixes:
                if row[ix[shop_key(shop, prefix, "status")]] != FetchStatus.SUCCESS.value:
                    continue
                t = _parse_time(row[ix[shop_key(shop, prefix, "fetched_at")]])
                if t is None or now - t > SNS_TTL:
                    _clear(row, ix, shop, prefix, EXPIRED_ISSUE, now)
                    label = SHOP_BY_ID[shop].label
                    report["cleared"][label] = report["cleared"].get(label, 0) + 1

    updates, expected, per_sheet = _plan(client, specs, enabled, decide)
    _write_and_verify(client, updates, expected)
    report["sheets"] = per_sheet
    report["write_ranges"] = len(updates)
    return report

