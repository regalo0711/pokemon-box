"""Daily official-site check inside the scheduled publish-all (no new cron).

Once per JST day, on the first scheduled run at or after 09:00 JST, the
official product lists (pokemon-card.com, onepiece-cardgame.com) are read,
compared with 商品マスタ and this run's store listings
(``master_registry.plan``), and — when 「商品マスタ自動登録」 is ON — the
certain new products are appended to 商品マスタ before the prices are
published, so they get a row in their comparison sheet in the same run
(blank prices until a store lists them, never 0).

Switches (設定・ログ row 1, a heading with its value in the cell to its right,
found by heading like 表示順/M1; staff may edit the values):
  「新商品検知」       ON: run the daily check.  Anything else: no official access.
  「商品マスタ自動登録」 ON: write the certain new products.  Else: report only.
Only an exact ON (half-width capitals) is ON.  A missing heading is OFF
(not set up yet); OFF is OFF; any other value (blank, 「on」, 「はい」 …) is OFF
with a 「設定異常」 warning in the run log.

When the check has completed for the day is remembered in the existing run
log: a 「公式確認」 row with 状態 success (店舗「公式サイト」).  A failed or
partial check writes 「公式確認」 error, so the next scheduled run of the same
day retries (registration is idempotent).  No new sheet, no new cell.

Review surface: run-log rows of 種別 「新商品」 / 「要確認」 (店舗 = 店舗名 or
公式サイト) whose 詳細 holds 商品名, 商品区分, 公式URL, 自動登録結果 and
要確認理由; the run-log 実行日時 is the 検知日時.  A row identical to one
still in the log (same 種別, 店舗, 詳細) is not written again.

Nothing here raises into the price pipeline: every failure becomes a log
entry and a warning; the prices are published as usual.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import master_registry
from .sheet_logging import LAST_ROW, _log_header_row
from .sheet_schema import LOG_PUBLIC_LAST_COLUMN, LOG_SHEET, MASTER_SHEET, before_private, column_letter, product_label
from .shops import SHOP_BY_ID

JST = timezone(timedelta(hours=9))

DETECT_HEADER = "新商品検知"
REGISTER_HEADER = master_registry.SETTING_HEADER  # 商品マスタ自動登録
APPROVAL_HEADER = "自動登録の承認"
ON, OFF = "ON", "OFF"
# Where ``add_settings`` puts the settings: O1:P1, Q1:R1 and S1:T1 (N stays
# blank as a gap after 表示順 L1:M1; K is 店舗表示順).
SETTING_CELLS = ((DETECT_HEADER, 14, OFF), (REGISTER_HEADER, 16, OFF), (APPROVAL_HEADER, 18, ""))

CHECK_KIND = "公式確認"
NEW_KIND = "新商品"
REVIEW_KIND = "要確認"
OFFICIAL_SHOP = "公式サイト"
SETTINGS_KIND = "設定異常"
CHECK_HOUR_JST = 9
# preview (dry-run only): the check now, whatever 新商品検知 and the day
# marker say, never writing 商品マスタ; the plan is returned for the summary.
MODES = ("off", "auto", "force", "preview")
# Official records released before this many days ago are only counted (the
# official back catalogue is never logged item by item or registered).
RECENT_DAYS = master_registry.RECENT_DAYS
REVIEW_LIMIT = 30      # new review rows per check (the rest is counted)
MAX_APPENDS = 10       # more new products at once looks like a parser fault
MASTER_RANGE = f"'{MASTER_SHEET}'!A1:Z"


# --- switches -------------------------------------------------------------------
def read_switch(row1: list | None, header: str) -> tuple[bool, str]:
    """(ON?, warning).  Exactly one heading and the value ON → True."""
    row = list(row1 or [])
    hits = [n for n, v in enumerate(row) if str(v).strip() == header]
    if not hits:
        return False, ""
    if len(hits) > 1:
        return False, f"1行目に「{header}」の見出しが{len(hits)}つあります。OFFとして扱いました"
    value = row[hits[0] + 1] if hits[0] + 1 < len(row) else ""
    if value == ON:
        return True, ""
    if value == OFF:
        return False, ""
    cell = f"{column_letter(hits[0] + 1)}1"
    return False, (f"「{header}」（{cell}）の値「{value}」は ON / OFF ではありません。"
                   "OFFとして扱いました（半角大文字の ON または OFF を入れてください）")


@dataclass
class Switches:
    detect: bool
    register: bool
    warnings: list = field(default_factory=list)
    approved: list = field(default_factory=list)  # series codes / prefixes


def read_approvals(row1: list | None) -> tuple[list[str], str]:
    """「自動登録の承認」: series codes (PEB-01) or prefixes (PEB) the operator
    approved for registration although the parser asks for a review (e.g.
    the first product of a new series).  Blank: none."""
    row = list(row1 or [])
    hits = [n for n, v in enumerate(row) if str(v).strip() == APPROVAL_HEADER]
    if not hits:
        return [], ""
    if len(hits) > 1:
        return [], f"1行目に「{APPROVAL_HEADER}」の見出しが{len(hits)}つあります。承認なしとして扱いました"
    value = row[hits[0] + 1] if hits[0] + 1 < len(row) else ""
    codes = master_registry.parse_approvals(value)
    words = [w for w in str(value or "").replace("、", ",").replace("\n", ",").split(",") if w.strip()]
    if words and len(codes) < len({w.strip() for w in words}):
        return codes, (f"「{APPROVAL_HEADER}」の値「{value}」に型番として読めないものがあります"
                       "（読めた分: " + ("・".join(codes) or "なし") + "）")
    return codes, ""


def switches(row1: list | None) -> Switches:
    detect, w1 = read_switch(row1, DETECT_HEADER)
    register, w2 = read_switch(row1, REGISTER_HEADER)
    approved, w3 = read_approvals(row1)
    return Switches(detect, register, [w for w in (w1, w2, w3) if w], approved)


# --- once per JST day -------------------------------------------------------------
def _log_rows(rows: list | None) -> list[list]:
    if not rows:
        return []
    try:
        start = _log_header_row(rows)
    except ValueError:
        return []
    return [(list(r) + [""] * 6)[:6] for r in rows[start:]]


def last_success(log_rows: list | None) -> str | None:
    """実行日時 (JST, 'YYYY-MM-DD HH:MM') of the newest 「公式確認」 success."""
    found = None
    for row in _log_rows(log_rows):
        if row[2] == CHECK_KIND and row[3] == "success" and isinstance(row[0], str):
            found = row[0]  # later rows are newer
    return found


def is_due(log_rows: list | None, now: datetime, mode: str) -> tuple[bool, str]:
    """Whether this run does the official check, and why (Japanese)."""
    if mode == "force":
        return True, "手動指定（force）"
    if mode != "auto":
        return False, "この実行では公式確認を行わない"
    local = now.astimezone(JST)
    if local.hour < CHECK_HOUR_JST:
        return False, f"{CHECK_HOUR_JST}:00（日本時間）より前"
    last = last_success(log_rows)
    if last and last[:10] == local.strftime("%Y-%m-%d"):
        return False, f"本日実施済み（{last}）"
    return True, f"本日未実施（前回成功 {last or 'なし'}）"


# --- official fetch ----------------------------------------------------------------
def default_fetchers(now: datetime, raw_dir: Path | None = None
                     ) -> dict[str, Callable[[list, list], dict]]:
    """Gentle daily reads (each fetcher gets the 商品マスタ rows as dicts and
    this run's store listing names):
    ポケカ: ``official_pokemon.run_check(mode="daily")`` — products released
    from RECENT_DAYS ago on, about 3 requests ≥2 s apart, with its
    registration policy; ワンピ: ``official_onepiece.daily_check`` — the
    booster index, about 3 requests 3 s apart, with its policy."""
    from . import official_onepiece, official_pokemon
    local = now.astimezone(JST)
    folder = (raw_dir / "official") if raw_dir is not None else None
    return {
        "pokemon": lambda master, names: official_pokemon.run_check(
            master, mode="daily", today=local.date(), listing_names=names, now=local,
            raw_dir=(folder / "pokemon") if folder else None),
        "one_piece": lambda master, names: official_onepiece.daily_check(
            master, now=local.replace(microsecond=0).isoformat(),
            raw_dir=(folder / "one_piece") if folder else None),
    }


SOURCE_LABELS = {"pokemon": "ポケカ公式", "one_piece": "ワンピ公式"}


_INCOMPLETE = "公式一覧の取得が不完全なため自動登録しない"


def _source_outcome(result) -> tuple[bool, list, str]:
    """(complete?, usable records, error) of either parser's result shape.

    The parsers' registration decision travels with each record
    (``registration`` for ONE PIECE, ``policy`` for Pokémon).  Of a partial
    result only review is possible: every record of an incomplete source is
    marked ``fetch_incomplete`` (the planner never registers it, approval or
    not), whatever reason the parser gave for its review."""
    ok, records, error = _source_outcome_raw(result)
    if not ok:
        records = [dict(r, fetch_incomplete=True) for r in records]
    return ok, records, error


def _source_outcome_raw(result) -> tuple[bool, list, str]:
    if not isinstance(result, dict):
        return False, [], f"想定外の結果: {type(result).__name__}"
    if "detection" in result and "fetch" in result:  # official_onepiece.daily_check
        ok = bool(result.get("ok"))
        records = []
        for entries in result["detection"].values():
            for entry in entries:
                records.append({**entry["record"], "registration": entry.get("registration")})
        return ok, records, str(result.get("error") or "")
    if "ok" in result:  # official_onepiece.fetch_official_products (no policy)
        ok = bool(result.get("ok"))
        return ok, list(result.get("records") or []) if ok else [], str(result.get("error") or "")
    status = result.get("status")  # official_pokemon
    errors = "; ".join(str(e.get("message") if isinstance(e, dict) else e)
                       for e in result.get("errors") or [])
    if status not in ("ok", "partial"):
        return False, [], errors
    if isinstance(result.get("policy"), dict):
        records = [r for group in result["policy"].values() for r in group]
    else:
        records = list(result.get("records") or [])
    if status != "ok":
        records = [dict(r, policy="review", policy_reason=_INCOMPLETE)
                   if r.get("policy") == "auto_register" else r for r in records]
    return status == "ok", records, errors


def store_listings(collected: dict) -> list[dict]:
    """This run's store listings (BOX + added categories) as planner dicts;
    failed stores are left out."""
    out = []
    for shop_id, info in (collected or {}).items():
        if info.get("state") == "error":
            continue
        result, extra = info.get("result"), info.get("categories")
        listings = list(result.raw) if result is not None else []
        if extra is not None:
            from collectors.extra import merge_raw
            listings = merge_raw(listings, extra.raw)
        for item in listings:
            if not item.product_name:
                continue  # not judged by the collector (publish reports it)
            fetched = item.fetched_at
            out.append({"shop_id": shop_id, "raw_name": item.raw_name,
                        "product_name": item.product_name, "category": item.category,
                        "price_group": item.price_group, "note": item.note,
                        "fetched_at": fetched.isoformat() if hasattr(fetched, "isoformat")
                        else str(fetched or "")})
    return out


# --- review rows -------------------------------------------------------------------
def review_detail(name: str, label: str, url: str, result: str, reason: str) -> str:
    return (f"商品名: {name}｜商品区分: {label}｜公式URL: {url or 'なし'}｜"
            f"自動登録結果: {result}｜要確認理由: {reason or 'なし'}")


def _recent(summary: dict, now: datetime, recent_days: int) -> bool:
    text = summary.get("release_date") or ""
    try:
        released = date.fromisoformat(text) if text else None
    except ValueError:
        released = None
    return released is None or released >= now.astimezone(JST).date() - timedelta(days=recent_days)


def _label_of(summary: dict) -> str:
    category = summary.get("category")
    if category in master_registry.CATEGORY_KINDS:
        return product_label(*master_registry.CATEGORY_KINDS[category])
    return "区分未定"


def review_entries(result: dict, *, registered: set, enabled: bool, failed: str,
                   now: datetime, recent_days: int = RECENT_DAYS) -> list[tuple]:
    """Run-log rows (kind, status, count, detail, shop) for the review surface."""
    entries = []
    for s in result["official"]["auto_register"]:
        pid = s["product_id"]
        name = s["short_name"] or s["official_name"]
        if pid in registered:
            outcome, status = f"登録済み（{pid}）", "success"
        elif failed:
            # Fixed text: the same failure is not logged again every run
            # (the cause is in the 公式確認 row and the Actions log).
            outcome, status = "登録失敗（原因は同じ実行の「公式確認」の行）", "error"
        elif not enabled:
            outcome, status = "自動登録OFFのため未登録", "info"
        else:
            outcome, status = "未登録", "warning"
        entries.append((NEW_KIND, status, 1,
                        review_detail(name, _label_of(s), s["official_url"], outcome, ""),
                        OFFICIAL_SHOP))
    for s in result["official"]["needs_review"]:
        if not _recent(s, now, recent_days):
            continue  # the back catalogue is counted in the summary only
        entries.append((REVIEW_KIND, "warning", 1, review_detail(
            s["short_name"] or s["official_name"], _label_of(s), s["official_url"],
            "未登録（要確認）", s["reason"]), OFFICIAL_SHOP))
    for c in result.get("date_conflicts", []):
        entries.append((REVIEW_KIND, "warning", 1, review_detail(
            c["display_name"], "", c["official_url"], "発売日は変更していない", c["reason"]),
            OFFICIAL_SHOP))
    for e in result["store"]["unmatched"]:
        if e.get("action") != "要確認":
            continue
        entries.append((REVIEW_KIND, "warning", 1, review_detail(
            e["raw_name"], e["label"], e.get("official_url", ""), e["result"], e["reason"]),
            e["shop"]))
    return entries


def dedupe(entries: list[tuple], log_rows: list | None) -> tuple[list[tuple], int]:
    """Entries not already in the run log (same 種別, 店舗, 詳細); (new, skipped)."""
    seen = {(r[2], r[1], str(r[5])[:500]) for r in _log_rows(log_rows)}
    out, skipped = [], 0
    for kind, status, count, detail, shop in entries:
        key = (kind, shop, str(detail)[:500])
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        out.append((kind, status, count, detail, shop))
    return out, skipped


# --- registration ------------------------------------------------------------------
def _same(a, b) -> bool:
    return ("" if a is None else a) == ("" if b is None else b)


def _write_and_verify(client, result: dict, before: list) -> list[str]:
    """Write the plan to 商品マスタ without ever overwriting a row typed or
    inserted by staff meanwhile; returns the IDs appended.

    * New products: values.append (OVERWRITE): Sheets puts them after the
      last row of the table at the moment of the write, so a row typed or
      inserted meanwhile is never written over, and the grid size does not
      change (a backup stays restorable).  Only when 商品マスタ has no blank
      row inside its data (otherwise the "table" would end early and the
      rows after a gap could be overwritten): then nothing is written.
    * 別名 / 発売日 of existing products: the row is found again by product
      ID in the read-back, and the cell is written only while it still holds
      the value the plan was made from (a hand edit wins; that change is
      skipped and reported).
    * Read-back: every product ID that existed before is still there exactly
      once, and each new product is there exactly once with its values."""
    cols = master_registry.header_index(before[0], master_registry.MASTER_COLUMNS)
    pid_col = cols["product_id"]
    existing = [r[pid_col] for r in before[1:] if len(r) > pid_col and r[pid_col]]
    appended = [a["values"] for a in result["master_appends"]]
    after = before
    if appended:
        filled = [any(v not in ("", None) for v in r) for r in before]
        last = max((n for n, f in enumerate(filled) if f), default=0)
        if not all(filled[:last + 1]):
            gap = filled.index(False) + 1
            raise RuntimeError(f"商品マスタの{gap}行目が空行のため、新商品の行を追加しない"
                               "（空行を削除すると次の確認で追加）")
        client.append_values(f"'{MASTER_SHEET}'!A1:{column_letter(len(before[0]) - 1)}", appended,
                             "OVERWRITE")
        after = client.get_values(MASTER_RANGE)
        _check_rows(after, existing, appended, pid_col)
    updates = _located_updates(result, after, cols)
    skipped = len(result["alias_updates"]) + len(result.get("date_updates", [])) - len(updates)
    if updates:
        client.batch_update_values([w for u in updates for w in u["writes"]])
        after = client.get_values(MASTER_RANGE)
        _check_rows(after, existing, appended, pid_col)
        for u in updates:
            for w, (row, col) in zip(u["writes"], u["cells"]):
                got = after[row - 1][col] if row - 1 < len(after) and col < len(after[row - 1]) else ""
                if not _same(got, w["values"][0][0]):
                    raise RuntimeError(f"商品マスタ {row}行目の更新の読み戻しが一致しない")
    if skipped:
        print(f"::warning title=商品マスタ自動登録::別名・発売日の更新 {skipped}件は、"
              "実行中に手で変更されたため行わなかった")
    return [v[pid_col] for v in appended]


def _check_rows(after: list, existing: list, appended: list, pid_col: int) -> None:
    ids = [r[pid_col] for r in after[1:] if len(r) > pid_col and r[pid_col]]
    count = {}
    for pid in ids:
        count[pid] = count.get(pid, 0) + 1
    lost = [pid for pid in existing if count.get(pid, 0) != 1]
    if lost:
        raise RuntimeError(f"商品マスタの既存行が変わった（{lost[:3]}）")
    for values in appended:
        rows = [r for r in after[1:] if len(r) > pid_col and r[pid_col] == values[pid_col]]
        if len(rows) != 1 or not all(_same(x, y) for x, y in zip(rows[0], values)):
            raise RuntimeError(f"商品マスタの追加行の読み戻しが一致しない（{values[pid_col]}）")


def _located_updates(result: dict, rows: list, cols: dict) -> list[dict]:
    """Alias / date updates re-addressed to the row that holds their product
    ID now, kept only while the cells still hold what the plan was made from."""
    where = {}
    for n, r in enumerate(rows[1:], start=2):
        if len(r) > cols["product_id"] and r[cols["product_id"]]:
            where.setdefault(r[cols["product_id"]], []).append(n)

    def cell(n, col):
        r = rows[n - 1]
        return r[col] if col < len(r) else ""
    out = []
    for u in result["alias_updates"]:
        found = where.get(u["product_id"], [])
        before = [a for a in u["before"].split("\n") if a]
        if len(found) != 1 or master_registry._split_aliases(cell(found[0], cols["aliases"])) != before:
            continue
        n = found[0]
        out.append({"cells": [(n, cols["aliases"])], "writes": [
            {"range": f"'{MASTER_SHEET}'!{column_letter(cols['aliases'])}{n}",
             "values": [[u["after"]]]}]})
    for u in result.get("date_updates", []):
        found = where.get(u["product_id"], [])
        if len(found) != 1:
            continue
        n = found[0]
        current = master_registry.master_date(cell(n, cols["release_date"]))
        shown = current.strftime("%Y/%m/%d") if current else str(cell(n, cols["release_date"]) or "")
        if shown != u["before"]:
            continue
        date_value, notes = u["writes"][0]["values"][0][0], u["writes"][1]["values"][0][0]
        out.append({"cells": [(n, cols["release_date"]), (n, cols["notes"])], "writes": [
            {"range": f"'{MASTER_SHEET}'!{column_letter(cols['release_date'])}{n}",
             "values": [[date_value]]},
            {"range": f"'{MASTER_SHEET}'!{column_letter(cols['notes'])}{n}",
             "values": [[notes]]}]})
    return out


@dataclass
class CheckResult:
    ran: bool = False
    state: str = "skipped"          # skipped / success / error
    reason: str = ""
    entries: list = field(default_factory=list)
    registered: list = field(default_factory=list)   # product IDs written this run
    summary: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ran": self.ran, "state": self.state, "reason": self.reason,
                "registered": self.registered, "summary": self.summary}


def run_check(client, *, mode: str, row1: list | None, log_rows: list | None,
              collected: dict, now: datetime, fetchers: dict | None = None,
              raw_dir: Path | None = None) -> CheckResult:
    """The daily check.  Never raises; returns the log entries to write."""
    out = CheckResult()
    try:
        sw = switches(row1)
        if mode in ("auto", "force", "preview"):
            out.entries += [(SETTINGS_KIND, "warning", 0, w, "全店舗") for w in sw.warnings]
        if mode == "preview":
            # Read-only look at what the check would do: register is forced
            # OFF, so nothing is written to 商品マスタ whatever the switch says.
            out.ran, out.reason = True, "プレビュー（商品マスタには書き込まない）"
            _run(client, out, Switches(True, False, sw.warnings, sw.approved),
                 log_rows=log_rows, collected=collected, now=now,
                 fetchers=fetchers if fetchers is not None else default_fetchers(now, raw_dir),
                 raw_dir=raw_dir)
            out.summary["switches"] = {DETECT_HEADER: ON if sw.detect else OFF,
                                       REGISTER_HEADER: ON if sw.register else OFF,
                                       APPROVAL_HEADER: "・".join(sw.approved)}
            return out
        if mode not in ("auto", "force"):
            out.reason = "この実行では公式確認を行わない"
            return out
        if not sw.detect:
            out.reason = "「新商品検知」がONでない"
            if sw.register:
                print("::warning title=商品マスタ自動登録::「新商品検知」がONでないため、"
                      "自動登録も行いません")
            return out
        due, out.reason = is_due(log_rows, now, mode)
        if not due:
            return out
        out.ran = True
        _run(client, out, sw, log_rows=log_rows, collected=collected, now=now,
             fetchers=fetchers if fetchers is not None else default_fetchers(now, raw_dir),
             raw_dir=raw_dir)
    except Exception as exc:  # pragma: no cover - last-resort guard
        out.state = "error"
        out.entries.append((CHECK_KIND, "error", 0,
                            f"公式確認を中断（価格の反映は続行）: {type(exc).__name__}: {exc}",
                            OFFICIAL_SHOP))
    for kind, status, _, detail, shop in out.entries:
        if status in ("error", "warning") and kind in (CHECK_KIND, SETTINGS_KIND):
            print(f"::warning title={kind}::{shop}: {str(detail)[:300]}")
    return out


def _run(client, out: CheckResult, sw: Switches, *, log_rows, collected, now, fetchers,
         raw_dir) -> None:
    records, sources, problems = [], {}, []
    listings = store_listings(collected)
    failed = ""
    registered: list[str] = []
    result = None
    try:
        master = client.get_values(MASTER_RANGE)
        from .official_pokemon import master_rows_from_grid
        master_dicts = master_rows_from_grid(master)
    except Exception as exc:
        problems.append(f"商品マスタを読めない: {type(exc).__name__}: {exc}")
        master, master_dicts = None, None
    names = sorted({n for l in listings for n in (l["raw_name"], l["product_name"]) if n})
    for key in ("pokemon", "one_piece") if master is not None else ():
        fetch = fetchers.get(key)
        if fetch is None:
            continue
        try:
            complete, got, error = _source_outcome(fetch(master_dicts, names))
        except Exception as exc:  # a fetcher must not stop anything
            complete, got, error = False, [], f"{type(exc).__name__}: {exc}"
        sources[key] = {"complete": complete, "records": len(got), "error": error}
        records += got
        if not complete:
            problems.append(f"{SOURCE_LABELS[key]}の取得失敗: {error or '不明'}")
    try:
        if master is None:
            raise RuntimeError("商品マスタ未読込")
        # 商品マスタ is read again right before planning and writing (a hand
        # edit made while the official sites were read is the input).
        if records:
            master = client.get_values(MASTER_RANGE)
        result = master_registry.plan(master, official_records=records, listings=listings,
                                      enabled=sw.register, now=now, approved_codes=sw.approved)
        appends = result["master_appends"]
        if sw.register and len(appends) > MAX_APPENDS:
            failed = (f"新商品が{len(appends)}件（上限{MAX_APPENDS}件）。公式サイトの解析異常の"
                      "可能性があるため書き込みを止めた")
        elif sw.register and result["writes"]:
            try:
                registered = _write_and_verify(client, result, master)
            except Exception as exc:
                failed = f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        if master is not None:
            problems.append(f"照合・登録の失敗: {type(exc).__name__}: {exc}")
        result = None
    if failed:
        problems.append(f"商品マスタ自動登録の失敗: {failed}")
    out.registered = registered
    if result is not None:
        entries = review_entries(result, registered=set(registered), enabled=sw.register,
                                 failed=failed, now=now)
        fresh, skipped = dedupe(entries, log_rows)
        shown = fresh[:REVIEW_LIMIT]
        out.entries += shown
        counts = {k: len(v) for k, v in result["official"].items()}
        out.summary = {"sources": sources, "official": counts,
                       "registered": registered, "would_register": [
                           a["values"][result_index(master)] for a in result["master_appends"]],
                       "alias_updates": [u["product_id"] for u in result["alias_updates"]],
                       "date_updates": [u["product_id"] for u in result["date_updates"]],
                       "date_conflicts": len(result["date_conflicts"]),
                       "review_logged": len(shown), "review_already_logged": skipped,
                       "review_not_logged": len(fresh) - len(shown),
                       "store_listings": result["store"]["listings"],
                       "store_unmatched": len(result["store"]["unmatched"]),
                       "plan": plan_rows(result, now)}
    out.state = "error" if problems else "success"
    out.entries.append((CHECK_KIND, out.state, len(registered),
                        _summary_text(sources, out.summary, sw, problems), OFFICIAL_SHOP))
    if raw_dir is not None:
        try:
            folder = Path(raw_dir) / "official"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "check.json").write_text(json.dumps(
                {"checked_at": now.isoformat(), "state": out.state, "problems": problems,
                 "summary": out.summary, "plan": result}, ensure_ascii=False, indent=1,
                default=str), encoding="utf-8")
        except Exception as exc:  # pragma: no cover - the artifact is optional
            print(f"::warning title=公式確認の保存::{type(exc).__name__}: {exc}")


PLAN_HEADERS = ("判定", "商品名", "商品区分", "型番", "発売日", "公式URL", "理由")


def plan_rows(result: dict, now: datetime, recent_days: int = RECENT_DAYS) -> list[dict]:
    """The registration plan as rows (Japanese headings): every product that
    would be registered, and the recent / undated official products that
    need a review (the back catalogue is only counted)."""
    rows = []
    for outcome, label in (("auto_register", "自動登録する"), ("needs_review", "要確認")):
        for s in result["official"][outcome]:
            if outcome == "needs_review" and not _recent(s, now, recent_days):
                continue
            rows.append({"判定": label, "商品名": s["short_name"] or s["official_name"],
                         "商品区分": _label_of(s), "型番": s.get("series_code") or "",
                         "発売日": s.get("release_date") or "未定",
                         "公式URL": s.get("official_url") or "",
                         "理由": s.get("reason") or s.get("method") or ""})
    return rows


def preview_markdown(check: dict) -> str:
    """The plan of a preview run as Markdown for the GitHub Actions summary."""
    summary = check.get("summary") or {}
    lines = ["## 公式サイトの新商品確認（プレビュー・商品マスタには書き込まない）", ""]
    if not check.get("ran"):
        return "\n".join(lines + [f"実行せず: {check.get('reason') or ''}", ""])
    switches = summary.get("switches") or {}
    if switches:
        lines += ["現在の設定: " + "・".join(f"{k} {v or '（空欄）'}" for k, v in switches.items()), ""]
    for key, value in (summary.get("sources") or {}).items():
        state = "取得完了" if value.get("complete") else f"取得失敗（{value.get('error') or '不明'}）"
        lines.append(f"- {SOURCE_LABELS.get(key, key)}: {value.get('records', 0)}件・{state}")
    counts = summary.get("official") or {}
    if counts:
        lines.append(f"- 判定: 既存 {counts.get('existing', 0)}・自動登録する "
                     f"{counts.get('auto_register', 0)}・要確認 {counts.get('needs_review', 0)}"
                     f"・対象外 {counts.get('excluded', 0)}・旧商品（店舗掲載なし） "
                     f"{counts.get('not_listed', 0)}")
        lines.append(f"- 別名追加の予定 {len(summary.get('alias_updates') or [])}件・発売日更新の予定 "
                     f"{len(summary.get('date_updates') or [])}件")
    if check.get("state") == "error":
        lines.append("- 一部失敗: 「公式確認」の詳細を参照（この実行では何も書き込んでいない）")
    rows = summary.get("plan") or []
    lines.append("")
    if not rows:
        lines.append("自動登録・要確認の対象はありません。")
    else:
        lines.append("| " + " | ".join(PLAN_HEADERS) + " |")
        lines.append("|" + "---|" * len(PLAN_HEADERS))
        for row in rows:
            cells = [str(row.get(h, "")).replace("|", "／").replace("\n", " ") for h in PLAN_HEADERS]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines + [""])


def result_index(master: list) -> int:
    return master_registry.header_index(master[0], master_registry.MASTER_COLUMNS)["product_id"]


def _summary_text(sources: dict, summary: dict, sw: Switches, problems: list) -> str:
    parts = ["・".join(f"{SOURCE_LABELS[k]} {v['records']}件"
                      f"{'' if v['complete'] else '（取得失敗）'}" for k, v in sources.items())
             or "公式サイト未取得"]
    if summary:
        c = summary["official"]
        registered = len(summary["registered"])
        new = c.get("auto_register", 0)
        parts.append(
            f"既存 {c.get('existing', 0)}・新商品 {new}（"
            + (f"登録 {registered}" if sw.register else "自動登録OFFのため未登録") + "）"
            f"・要確認 {c.get('needs_review', 0)}・対象外 {c.get('excluded', 0)}"
            f"・旧商品（店舗掲載なし） {c.get('not_listed', 0)}")
        parts.append(f"別名追加 {len(summary['alias_updates']) if sw.register else 0}"
                     f"・発売日更新 {len(summary['date_updates']) if sw.register else 0}"
                     f"・発売日の相違 {summary['date_conflicts']}")
        parts.append(f"確認一覧 新規記録 {summary['review_logged']}・記録済み "
                     f"{summary['review_already_logged']}"
                     + (f"・省略 {summary['review_not_logged']}"
                        if summary["review_not_logged"] else ""))
    if problems:
        parts.append("；".join(problems) + "（次の定期実行で再試行。価格の反映は完了）")
    return "｜".join(parts)


# --- one-time setup ------------------------------------------------------------------
SORT_HEADER = "表示順"  # L1; its dropdown sits in M1 (store_order)


def _validation_cells(client) -> dict:
    """{(row, col): rule} of 設定・ログ, read the way the backup reads it."""
    doc = client.get_structure([LOG_SHEET])
    sheet = next(s for s in doc["sheets"] if s["properties"]["title"] == LOG_SHEET)
    out = {}
    for r, row in enumerate(((sheet.get("data") or [{}])[0]).get("rowData", [])):
        for c, cell in enumerate(row.get("values", [])):
            if cell.get("dataValidation"):
                out[(r, c)] = cell["dataValidation"]
    return out


def add_settings(client) -> dict:
    """Make 設定・ログ row 1 carry the 新商品検知 / 商品マスタ自動登録 / 自動登録の
    承認 settings; safe to run any number of times.

    - A setting whose heading exists keeps its cell and value (ON stays ON, the
      approval list stays).  Only missing settings are written, with their
      initial values (OFF, OFF, blank), into their usual cells O1:P1, Q1:R1,
      S1:T1, and only if those cells (rows above the run log) are empty.
    - Missing columns are appended at the right edge (no cell moves).  Google
      Sheets copies the last column's input rule (M1: the 表示順 dropdown) into
      appended columns: those copies, and copies of that dropdown already in
      N1..T1, are removed.  No other input rule is touched.
    - Nothing to do → no write at all.
    The result lists every cell written or cleared, for the caller's check."""
    from .sheet_logging import read_layout
    # Only GitHub's blocks of 設定・ログ are read (settings_layout): the
    # private 当店買取設定 area (old layout: V and right; new layout: A1:K57
    # around the store table, AH60.., AS:CB) is never read, checked or written.
    layout = read_layout(client)
    rows, located = layout["rows"], layout["located"]
    for _, col, _ in SETTING_CELLS:
        for c in (col, col + 1):
            if not located.is_managed(0, c):
                raise ValueError(f"{LOG_SHEET}!{column_letter(c)}1 is not a GitHub settings cell "
                                 "in this layout; settings not added")
    row1 = [str(v).strip() for v in before_private(rows[0] if rows else [])]
    for header, _, _ in SETTING_CELLS:
        if row1.count(header) > 1:
            raise ValueError(f"「{header}」の見出しが1行目に{row1.count(header)}つあります。手で1つにしてください")
    missing = [(h, col, v) for h, col, v in SETTING_CELLS if h not in row1]
    before = switches(row1)
    for n, row in enumerate(rows[:layout["log_row"] - 1], start=1):
        for _, col, _ in missing:
            for c in (col, col + 1):
                if c < len(row) and row[c] not in ("", None):
                    raise ValueError(f"{LOG_SHEET}!{column_letter(c)}{n} is not empty")
    props = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    sid = props[LOG_SHEET]["sheetId"]
    columns = props[LOG_SHEET]["gridProperties"]["columnCount"]
    needed = max((col + 2 for _, col, _ in missing), default=0)
    columns_added = max(0, needed - columns)
    if columns_added:
        client.batch_update([{"appendDimension": {
            "sheetId": sid, "dimension": "COLUMNS", "length": columns_added}}])

    # Copies of the 表示順 dropdown to its right in row 1 (up to T1), and any rule
    # in the columns just appended: never wanted on the settings.
    # Any row: a rule in N..T equal to the rule of the same row's 表示順 value
    # column (M) is a copy made by an append (production run #61).
    validation = _validation_cells(client)
    sort_col = row1.index(SORT_HEADER) + 1 if SORT_HEADER in row1 else None
    last = max(col + 1 for _, col, _ in SETTING_CELLS)
    stray = sorted(
        (r, c) for (r, c), rule in validation.items()
        if ((columns_added and c >= columns)
            or (sort_col is not None and sort_col < c <= last
                and validation.get((r, sort_col)) == rule))
        # Never an input rule outside GitHub's blocks (the operator's own
        # dropdowns, e.g. 買取モード, share columns with the settings).
        and located.is_managed(r, c))
    if stray:
        client.batch_update([{"setDataValidation": {"range": {
            "sheetId": sid, "startRowIndex": r, "endRowIndex": r + 1,
            "startColumnIndex": c, "endColumnIndex": c + 1}}} for r, c in stray])

    data = [{"range": f"'{LOG_SHEET}'!{column_letter(col)}1:{column_letter(col + 1)}1",
             "values": [[header, value]]} for header, col, value in missing]
    if data:
        from .settings_layout import check_writes
        check_writes(located, data)
        client.batch_update_values(data)
    changed = bool(data or stray or columns_added)
    if changed:
        from .settings_layout import read_settings
        check = read_settings(client, LAST_ROW)
        row = [str(v).strip() for v in before_private(check[0] if check else [])]
        sw = switches(row)
        added = {h for h, _, _ in missing}
        expected = (False if DETECT_HEADER in added else before.detect,
                    False if REGISTER_HEADER in added else before.register,
                    [] if APPROVAL_HEADER in added else before.approved)
        if (not all(h in row for h, _, _ in SETTING_CELLS)
                or (sw.detect, sw.register, sw.approved) != expected):
            # Name only the settings, never echo the row (no other cell value).
            missing_now = [h for h, _, _ in SETTING_CELLS if h not in row]
            raise RuntimeError(f"settings read-back differs: missing {missing_now}, "
                               f"read {(sw.detect, sw.register, sw.approved)} "
                               f"expected {expected}")
        if any(k in _validation_cells(client) for k in stray):
            raise RuntimeError("copied input rules are still on the settings cells")
    return {"added": bool(missing), "settings_added": [h for h, _, _ in missing],
            "kept": [h for h, _, _ in SETTING_CELLS if h in row1],
            "cells": [d["range"] for d in data], "columns_added": columns_added,
            "written": {f"0,{col + k}": v for h, col, value in missing
                        for k, v in enumerate((h, value))},
            "validation_cleared": [f"{column_letter(c)}{r + 1}" for r, c in stray],
            "validation_cleared_keys": [f"{r},{c}" for r, c in stray],
            "reason": "" if changed else "already present"}
