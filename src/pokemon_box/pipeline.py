"""Collect every enabled store and publish them in one checked update.

A store that is OFF, on hold, misconfigured or failing is skipped or logged
on its own; the others are still published.  Only identity, structure or
authentication problems (raised by ``publish_prices``) stop the write, and
they are logged before re-raising.
"""
import argparse
import json
import os
import sys
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from collectors.common import CollectionResult

from .export import COUNT_KINDS, SORT_LOG_KIND, ShopRun, publish_prices
from .models import FetchStatus
from .sheet_logging import (COUNT_HEADINGS, LABEL_COUNT_KIND, LAST_ROW, append_run_log,
                            append_run_logs,
                            check_count_drop, drop_repeated_entries, latest_log_detail,
                            previous_label_counts,
                            read_layout, store_settings, update_drop_alerts,
                            write_run_records)
from .shops import SHOP_BY_ID, SHOPS, Shop
from .sheet_schema import (LOG_PUBLIC_LAST_COLUMN, BOX_SPEC, CATEGORY_SPECS, LOG_SHEET, SORT_OPTIONS, SPEC_BY_KEY,
                           ComparisonSpec, status_label)


@dataclass
class StoreOutcome:
    label: str
    state: str                      # skipped / error / success / warning
    detail: str = ""
    counts: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    item_errors: list = field(default_factory=list)
    over_limit: list = field(default_factory=list)  # excluded by the price cap
    # Added categories (ポケカセット, ワンピースBOX): kept apart from the BOX
    # counts and settings columns, so 未開封 of a set never meets a BOX count.
    category_counts: dict = field(default_factory=dict)
    category_failures: dict = field(default_factory=dict)
    drop_alerts: list = field(default_factory=list)  # open 件数急減 alerts (H)


def run_all(client, *, only: tuple[str, ...] | None = None,
            factory: Callable[[Shop], object] = lambda shop: shop.load_collector(),
            now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
            raw_dir: Path | None = None, run_info: dict | None = None,
            categories: tuple[str, ...] = (), category_factory=None,
            official_check: str = "off", official_fetchers: dict | None = None,
            timing: dict | None = None, seven_day_reader=None) -> dict:
    """``raw_dir``: save collected raw data there before matching/writing.

    ``categories``: keys of the added comparison sheets to collect and publish
    (``sheet_schema.CATEGORY_SPECS``; default none, i.e. BOX only).  A category
    whose sheet does not exist yet is skipped with a log line; an unknown key
    is logged and ignored (BOX and the valid categories are still published).

    ``official_check``: off / auto (scheduled runs: once per JST day from
    09:00, see ``official_check``) / force / preview (dry-run only: the check
    now, never writing 商品マスタ); ``official_fetchers`` replace the
    official-site reads (tests).

    ``timing``: scheduled runs only (``schedule_timing.timing_from_env``);
    the price-fetch window and the 定期実行 record are added to it, and the
    record's run-log row is written with the run's other rows (no extra
    request).

    ``seven_day_reader``: ``seven_day.read_prices`` bound to the history
    files (None: not configured).  Used only when a layout-v3 sheet is
    published, once per run, at the publish time; a failure leaves the
    7日前価格 cells blank and adds a 7日前価格 warning to the run log."""
    # Only GitHub's blocks of 設定・ログ (settings_layout): row 1 also brings
    # the 新商品検知 / 商品マスタ自動登録 settings.  An ambiguous layout
    # raises here, before anything is collected or written.
    layout = read_layout(client)
    if timing is not None:
        # GAS launch / backup cron / resale: an update already done is not
        # fetched again (no store access, no history row; one log row).
        from .schedule_timing import SKIP_KIND, skip_reason
        try:
            reason = skip_reason(timing, layout["rows"], now())
        except Exception as exc:  # the check never stops an update
            print(f"::warning title=更新の省略判定::{type(exc).__name__}: {exc}（更新は実行）")
            reason = None
        if reason:
            timing["skipped"] = reason
            print(f"::notice title=更新の省略::{reason}")
            append_run_logs(client, [(SKIP_KIND, "info", 0, reason, "全店舗")])
            return {"skipped": reason}
    bad_categories = [k for k in categories if k not in SPEC_BY_KEY or k == "box"]
    categories = tuple(dict.fromkeys(k for k in categories if k not in bad_categories))
    # OFF stores (whether or not they are in ``only``): their kept prices are
    # set aside at once, never aggregated with the current ones.
    disabled = set()
    for shop in SHOPS:
        try:
            if not store_settings(layout, shop.label)["enabled"]:
                disabled.add(shop.shop_id)
        except ValueError:
            # 設定異常: the store is not collected, so its kept price must not
            # stay in 最高値 either (same as OFF).
            disabled.add(shop.shop_id)
    runs: list[ShopRun] = []
    outcomes: dict[str, StoreOutcome] = {}
    context = {}
    collected: dict[str, dict] = {}
    enabled: dict[str, bool] = {}
    if timing is not None:
        timing["fetch_started"] = now()
    for shop in SHOPS:
        if only is not None and shop.shop_id not in only:
            continue
        try:
            settings = store_settings(layout, shop.label)
        except ValueError as exc:
            outcomes[shop.label] = StoreOutcome(shop.label, "error", f"設定不正: {exc}")
            continue
        enabled[shop.shop_id] = bool(settings["enabled"])
        if not settings["enabled"]:
            outcomes[shop.label] = StoreOutcome(shop.label, "skipped", "取得OFF")
            continue
        if not shop.collector:
            outcomes[shop.label] = StoreOutcome(shop.label, "skipped", f"保留: {shop.hold_reason}")
            continue
        started = now()
        result = None
        try:
            result = factory(shop).collect_with_report()
            if not isinstance(result, CollectionResult):
                raise TypeError(f"collector returned {type(result).__name__}")
            warnings = check_count_drop(settings["counts"], result.counts,
                                        settings["threshold"], shop.label)
            # Conditions without a settings column are compared with the
            # counts kept in the run log; failed scopes are not compared.
            extra = {label: n for label, n in result.counts.items()
                     if label not in COUNT_HEADINGS.values() and label not in result.failures}
            if extra:
                scope = lambda label: (shop.label, "pokemon", "box", label)  # noqa: E731
                previous = previous_label_counts(client, shop.label, layout["rows"])
                warnings += check_count_drop(
                    {scope(k): v for k, v in previous.items() if k in extra},
                    {scope(k): v for k, v in extra.items()}, settings["threshold"])
            if shop.raw_only_reason:
                # Raw data only: nothing is compared, counted or written.
                result = CollectionResult([], {}, result.fetched_at, result.failures,
                                          result.raw, result.store_updated_at,
                                          result.store_updated_text)
                warnings = []
            item_errors = [r for r in result.records if r.status == FetchStatus.ERROR]
            over_limit = [r for r in result.records if r.status == FetchStatus.OVER_LIMIT]
        except Exception as exc:  # one store's crash never stops the others
            reason = f"取得失敗: {type(exc).__name__}: {exc}"
            outcomes[shop.label] = StoreOutcome(shop.label, "error", reason)
            collected[shop.shop_id] = {"state": "error", "detail": reason,
                                       "result": result if isinstance(result, CollectionResult)
                                       else None}
            context[shop.label] = (settings, None)
            runs.append(ShopRun(shop.shop_id, [], {"シュリンクあり": reason,
                                                   "シュリンクなし": reason}, started))
            continue
        state = "warning" if warnings or result.failures or item_errors else "success"
        detail = (f"原データのみ保存（{len(result.raw)}件）: {shop.raw_only_reason}"
                  if shop.raw_only_reason else "")
        collected[shop.shop_id] = {"state": state, "detail": detail, "result": result}
        outcomes[shop.label] = StoreOutcome(shop.label, state, detail, counts=result.counts,
                                            failures=result.failures, warnings=warnings,
                                            item_errors=item_errors, over_limit=over_limit)
        context[shop.label] = (settings, result.fetched_at)
        if result.records or result.failures:
            runs.append(ShopRun(shop.shop_id, result.records, result.failures,
                                result.fetched_at))

    specs, category_runs = _collect_categories(
        client, categories, category_factory, enabled, collected, outcomes, context, now,
        log_rows=layout["rows"])
    if timing is not None:
        timing["fetch_ended"] = now()

    from .raw_export import save_collected, save_matched
    saved = None
    if raw_dir is not None and collected:
        # Saved before 商品マスタ matching, aggregation and any sheet write.
        saved = save_collected(raw_dir, collected, run_info or {})
    summary = None
    category_summaries: dict[str, dict] = {}
    written_at: dict[str, datetime] = {}  # sheet -> when its prices were written
    # 表示順 (M1) comes with each sheet's own read; the run log read at the
    # start is the memory of the last valid one (no extra request).
    official = _official_check(client, official_check, layout["rows"], collected, now(),
                               official_fetchers, raw_dir)
    from .seven_day import LOG_KIND as SEVEN_DAY_KIND, SevenDayLookup
    seven_day = SevenDayLookup(seven_day_reader, now())
    publish_kwargs = {"disabled": disabled, "log_rows": layout["rows"],
                      "ensure_products": tuple(official.registered),
                      "seven_day": seven_day}
    if runs:
        try:
            summary = publish_prices(client, runs, **publish_kwargs)
            written_at[BOX_SPEC.sheet] = now()
        except Exception as exc:
            # The added categories are separate sheets: still published.
            category_summaries = _publish_categories(client, specs, category_runs,
                                                     **publish_kwargs)
            _show_updated(client, run_info, now(), None, outcomes, category_runs,
                          category_summaries, {})
            if saved is not None:
                save_matched(raw_dir, [], saved, error=f"{type(exc).__name__}: {exc}")
                # What the stores published is still an observation; it is
                # kept (unmatched) so the history can be recovered later.
                _save_history(raw_dir, run_info, outcomes, collected, enabled, None)
            kind = ("商品照合エラー" if "identity" in str(exc) or "master" in str(exc)
                    else "書き込み停止")
            failure = [(kind, "error", 0, str(exc), "全店舗")]
            if timing is not None:
                entry = _schedule_entry(timing, layout["rows"], now(), kind)
                if entry is not None:
                    failure.append(entry)
            try:
                append_run_logs(client, failure)
            except Exception as log_error:  # pragma: no cover - logged to stdout
                print("Could not record failure in 設定・ログ:", log_error)
            raise

    if not category_summaries:
        category_summaries = _publish_categories(client, specs, category_runs, **publish_kwargs)
    # Sheet properties read once after the prices are written, for the 最終更新
    # stamps and 店舗表示順 (neither changes a grid size or a sheet ID).
    tabs: dict = {}
    _show_updated(client, run_info, now(), (runs, summary), outcomes, category_runs,
                  category_summaries, written_at, tabs)
    sort = next((r["sort"] for r in [summary or {}, *category_summaries.values()]
                 if r.get("sort")), None)
    resolution = (summary or {}).get("resolution", [])
    resolution = resolution + [entry for result in category_summaries.values()
                               for entry in result.get("resolution", [])]
    if saved is not None and (summary is not None or category_summaries):
        save_matched(raw_dir, resolution, saved, {
            **(summary or {}), "categories": {
                k: {x: y for x, y in v.items() if x != "resolution"}
                for k, v in category_summaries.items()}})
    if summary is not None:
        summary = {k: v for k, v in summary.items() if k != "resolution"}
    category_summaries = {k: {x: y for x, y in v.items() if x != "resolution"}
                          for k, v in category_summaries.items()}
    for label, reason in (summary or {}).get("store_errors", {}).items():
        outcome = outcomes[label]
        outcome.state, outcome.detail = "error", reason
        context[label] = (context[label][0], None)  # nothing of it was published
    if raw_dir is not None and collected:
        _save_history(raw_dir, run_info, outcomes, collected, enabled,
                      resolution if summary is not None or category_summaries else None)
    # Store statuses and log rows are kept here and written together at the
    # end (one read and one write of 設定・ログ instead of one pair per row).
    statuses: list[tuple] = []
    entries: list[tuple] = []

    def log(kind, status, count, detail, *, shop):
        entries.append((kind, status, count, detail, shop))
    for label, outcome in outcomes.items():
        if label not in context:
            if outcome.state == "error":  # e.g. an invalid settings row
                log("設定異常", "error", 0, outcome.detail, shop=label)
            continue
        settings, fetched_at = context[label]
        complete = {k: v for k, v in outcome.counts.items() if k not in outcome.failures}
        try:
            # Open alerts stay in H (also through failed runs) until recovery.
            counted = (None if outcome.state == "error" or fetched_at is None
                       else {**complete, **outcome.category_counts})
            alerts, recovered = update_drop_alerts(settings.get("drop_alert", ""),
                                                   outcome.warnings, counted,
                                                   settings["threshold"], now())
            alert_lines = [a.line for a in alerts]
        except Exception as exc:  # pragma: no cover - never stops the run
            print(f"::warning title=件数急減警告::{label}: {type(exc).__name__}: {exc}")
            alerts, recovered = [], []
            alert_lines = [w.detail for w in outcome.warnings]
        outcome.drop_alerts = [a.line for a in alerts if not a.recovered]
        failure_lines = [f"{k}: {v}" for k, v in outcome.category_failures.items()]

        def warning_text(current, *, start=settings.get("drop_alert", ""), lines=alert_lines,
                         outcome=outcome, counted=counted, threshold=settings["threshold"],
                         at=now(), failure_lines=failure_lines):
            # H as read right before the write: a hand edit made during the
            # run (e.g. an alert cleared by the operator) is respected.
            if current != start:
                try:
                    lines = [a.line for a in update_drop_alerts(
                        current, outcome.warnings, counted, threshold, at)[0]]
                except Exception:  # pragma: no cover
                    pass
            return "\n".join(lines + failure_lines)
        error_text = "; ".join([outcome.detail] if outcome.state == "error" else
                               [f"{k}: {v}" for k, v in outcome.failures.items()])
        statuses.append((settings, complete, fetched_at, outcome.state,
                         {"warning": warning_text, "error": error_text}))
        if outcome.state == "error":
            log("取得失敗", "error", 0, outcome.detail, shop=label)
            continue
        total = sum(outcome.counts.values())
        if outcome.detail:  # raw-only store
            log("原データのみ", outcome.state, 0, outcome.detail, shop=label)
        else:
            log("全件取得", outcome.state, total,
                _count_detail(label, outcome.counts, summary, category_summaries), shop=label)
        for category, count in outcome.counts.items():
            if category not in COUNT_HEADINGS.values() and category not in outcome.failures:
                log(LABEL_COUNT_KIND, "info", count, category, shop=label)
        for category, count in outcome.category_counts.items():
            log(LABEL_COUNT_KIND, "info", count, category, shop=label)
        for w in outcome.warnings:
            log("件数急減", "warning", w.current, w.detail, shop=label)
        for alert in recovered:
            log("件数急減回復", "info", alert.current,
                f"{alert.scope}: 発生 {alert.occurred}、回復 {alert.recovered}"
                f"（減少前{alert.previous}件、今回{alert.current}件）", shop=label)
        for scope, reason in outcome.category_failures.items():
            log("取得異常", "error", 0, f"{label}/{scope}: {reason}", shop=label)
        for category, reason in outcome.failures.items():
            log("取得異常", "error", outcome.counts.get(category, 0),
                f"{label}/pokemon/box/{category}: {reason}", shop=label)
        notes = {(r.raw_name, r.raw_condition): r.note
                 for r in (collected.get(_shop_id(label), {}).get("result") or _EMPTY).raw}
        if outcome.over_limit:
            log("安全上限除外", "info", len(outcome.over_limit),
                "掲載価格1,000万円以上（取得失敗ではない。原データに保存）: "
                + "、".join(r.raw_name for r in outcome.over_limit[:10])
                + ("…" if len(outcome.over_limit) > 10 else ""), shop=label)
        for record in outcome.item_errors[:20]:
            note = notes.get((record.raw_name, record.raw_condition)) or "価格を採用できない"
            log("商品取得異常", "error", 1,
                f"{record.raw_name}/{record.raw_condition}: {note}", shop=label)
    for key, result in category_summaries.items():
        spec = SPEC_BY_KEY[key]
        if "error" in result:
            log("カテゴリ反映停止", "error", 0,
                f"{spec.sheet}: {result['error']}", shop="全店舗")
        elif "skipped" in result:
            log("カテゴリ未設定", "info", 0,
                f"{spec.sheet}: {result['skipped']}", shop="全店舗")
    for key in bad_categories:
        log("カテゴリ指定不正", "error", 0,
            f"categories の「{key}」は不明です（pokemon_sets / one_piece_box）。"
            "このカテゴリは実行せず、他は反映", shop="全店舗")
    for row in layout.get("ignored_rows", []):
        log("設定異常", "warning", 0,
            f"{LOG_SHEET} {row}行目: 店舗名のない行に値があるため無視しました"
            "（店舗の行と実行ログの間には書き込まないでください）", shop="全店舗")
    entries.extend(official.entries)
    seven_warnings = list(dict.fromkeys(
        r["seven_day"]["warning"] for r in [summary or {}, *category_summaries.values()]
        if (r.get("seven_day") or {}).get("warning")))
    for warning in seven_warnings:
        print(f"::warning title=7日前価格::{warning}")
        entries.append((SEVEN_DAY_KIND, "warning", 0, warning, "全店舗"))
    if sort is not None:
        entries.extend(_sort_entries(sort, layout["rows"]))
    product_order = (_sort_other_sheets(client, categories, layout["rows"], entries)
                     if summary is not None else {})
    known = {spec.sheet: tuple(r["store_order"])
             for spec, r in ((SPEC_BY_KEY["box"], summary or {}),
                             *((SPEC_BY_KEY[k], v) for k, v in category_summaries.items()))
             if r.get("store_order")}
    store_order = (_apply_store_order(client, entries, known, layout=layout, tabs=tabs)
                   if (summary is not None or category_summaries) else None)
    # Stamped with the run's clock: the 「公式確認」 day marker and the repeat check use it.
    logged_at = now()
    if timing is not None:
        entry = _schedule_entry(timing, layout["rows"], logged_at,
                                _run_result(outcomes, category_summaries, summary))
        if entry is not None:
            entries.append(entry)
    record_error = write_run_records(
        client, statuses, drop_repeated_entries(entries, layout["rows"], logged_at),
        now=logged_at)
    return {"publish": summary, "record_error": record_error, "categories": category_summaries, "store_order": store_order,
            "sort": sort, "product_order": product_order, "category_errors": bad_categories,
            "official": official.as_dict(), "seven_day": seven_day.as_dict(),
            "stores": {label: {"state": o.state, "detail": o.detail, "counts": o.counts,
                               "failures": o.failures,
                               "warnings": [w.detail for w in o.warnings],
                               "item_errors": len(o.item_errors),
                               "over_limit": len(o.over_limit),
                               "category_counts": o.category_counts,
                               "category_failures": o.category_failures,
                               "drop_alerts": o.drop_alerts}
                       for label, o in outcomes.items()}}


def _run_result(outcomes: dict, category_summaries: dict, summary) -> str:
    """Short result of the run as known when 設定・ログ is written."""
    failed = [label for label, o in outcomes.items() if o.state == "error"]
    failed += [SPEC_BY_KEY[k].sheet for k, r in category_summaries.items() if "error" in r]
    if summary is None and not category_summaries:
        return "反映なし"
    if failed:
        return "一部失敗（" + "、".join(failed) + "。他は反映）"
    if any(o.state == "warning" for o in outcomes.values()):
        return "反映完了（要確認あり）"
    return "反映完了"


def _schedule_entry(timing: dict, log_rows, at: datetime, result: str):
    """The 定期実行 run-log row (None if it cannot be built: the timing record
    never fails a run or hides its real error); the record is kept in
    ``timing`` for the summary."""
    try:
        return _build_schedule_entry(timing, log_rows, at, result)
    except Exception as exc:
        print(f"::warning title=定期実行の記録::{type(exc).__name__}: {exc}（価格の反映には影響なし）")
        return None


def _build_schedule_entry(timing: dict, log_rows, at: datetime, result: str) -> tuple:
    from .schedule_timing import build_record, log_entry
    record = build_record(job_started_at=timing.get("job_started_at"),
                          process_started_at=timing["process_started_at"],
                          fetch_started=timing.get("fetch_started"),
                          fetch_ended=timing.get("fetch_ended"),
                          ended_at=at, result=result, log_rows=log_rows,
                          launch=timing.get("launch"))
    timing["record"] = record
    return log_entry(record)


def _official_check(client, mode, log_rows, collected, at, fetchers, raw_dir):
    """The daily official-site check (``official_check.run_check``); never
    raises, so prices are published whatever happens there."""
    from .official_check import CheckResult, run_check
    try:
        return run_check(client, mode=mode, row1=(log_rows or [[]])[0], log_rows=log_rows,
                         collected=collected, now=at, fetchers=fetchers, raw_dir=raw_dir)
    except Exception as exc:  # pragma: no cover - run_check already guards itself
        print(f"::warning title=公式確認::{type(exc).__name__}: {exc}")
        return CheckResult(state="error", reason=str(exc))


def _sheet_props(client, tabs: dict) -> dict:
    """{title: sheet properties}, read once per ``tabs`` cache."""
    if "props" not in tabs:
        tabs["props"] = {s["properties"]["title"]: s["properties"]
                         for s in client.metadata()["sheets"]}
    return tabs["props"]


def _show_updated(client, run_info, categories_at, box, outcomes, category_runs,
                  category_summaries, written_at, tabs: dict | None = None) -> None:
    """最終更新 under 商品名 of every sheet whose prices were written in this
    run (never in a dry run; a failed or skipped sheet keeps its old time)."""
    from .layout import stamp_updated, store_outcome
    if (run_info or {}).get("mode") == "dry-run":
        return
    stamps = {}
    if box is not None and box[1] is not None and BOX_SPEC.sheet in written_at:
        runs, summary = box
        ran = {SHOP_BY_ID[r.shop_id].label for r in runs}
        crashed = [label for label, o in outcomes.items() if o.state == "error" and label not in ran]
        updated, missing = store_outcome(runs, summary, crashed)
        if updated:
            stamps[BOX_SPEC.sheet] = (written_at[BOX_SPEC.sheet], missing)
    for key, result in category_summaries.items():
        if "error" in result or "skipped" in result:
            continue
        updated, missing = store_outcome(category_runs.get(key) or [], result)
        if updated:
            stamps[SPEC_BY_KEY[key].sheet] = (categories_at, missing)
    props = None
    if stamps and tabs is not None:
        try:
            props = _sheet_props(client, tabs)
        except Exception:  # stamp_updated reads again and reports the failure
            props = None
    for warning in stamp_updated(client, stamps, props):
        print(f"::warning title=最終更新の表示::{warning}")


def _count_detail(label: str, counts: dict, summary: dict | None,
                  category_summaries: dict) -> str:
    """全件取得 detail: the store's listings, then per sheet how many were
    matched / compared / excluded and why (fetched and valid never mixed)."""
    parts = ["取得 " + ("、".join(f"{k} {v}件" for k, v in counts.items()) or "0件")]
    sheets = [("BOX価格比較", summary or {})]
    sheets += [(SPEC_BY_KEY[k].sheet, v) for k, v in category_summaries.items()]
    for sheet, result in sheets:
        c = (result.get("counts") or {}).get(label)
        if c:
            parts.append(f"{sheet}: " + "、".join(f"{k} {c[k]}" for k in COUNT_KINDS))
    return "｜".join(parts)


def _sort_entries(sort: dict, log_rows: list | None) -> list[tuple]:
    """Log rows for the 表示順 used: a warning if M1 is invalid; an info row
    (the remembered setting) when a valid one is first used or changed.
    ``log_rows``: 設定・ログ as read at the start of the run."""
    if sort.get("warning"):
        return [(SORT_LOG_KIND, "warning", 0, sort["warning"], "全店舗")]
    if log_rows is None:
        return []  # nothing read to compare with: remembered by the next publish
    try:
        last = latest_log_detail(None, SORT_LOG_KIND, "info", SORT_OPTIONS, rows=log_rows)
    except Exception:  # pragma: no cover - an unreadable log: remember again
        last = None
    if last != sort["order"]:
        return [(SORT_LOG_KIND, "info", 0, sort["order"], "全店舗")]
    return []


def _sort_other_sheets(client, published: tuple[str, ...], log_rows: list | None,
                       entries: list) -> dict:
    """Apply 表示順 to the added comparison sheets that this run did not
    publish, so every sheet follows the same setting.  Never raises; an
    error is added to the run's log ``entries``."""
    results = {}
    if all(spec.key in published for spec in CATEGORY_SPECS):
        return results  # scheduled runs publish (and sort) every sheet
    try:
        titles = {s["properties"]["title"] for s in client.metadata()["sheets"]}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    from .export import sort_comparison
    for spec in CATEGORY_SPECS:
        if spec.key in published or spec.sheet not in titles:
            continue
        try:
            results[spec.sheet] = sort_comparison(client, spec, log_rows=log_rows)
            results[spec.sheet].pop("sort", None)  # the run's own 表示順 is logged once
        except Exception as exc:
            results[spec.sheet] = {"error": f"{type(exc).__name__}: {exc}"}
            entries.append(("商品表示順", "error", 0,
                            f"{spec.sheet}: {results[spec.sheet]['error']}（並びは前回のまま）",
                            "全店舗"))
    return results


def _apply_store_order(client, log: list | None = None, known: dict | None = None, *,
                       layout: dict | None = None, tabs: dict | None = None) -> dict:
    """Apply 店舗表示順 after publishing.  Never stops the run: a bad setting
    or a sheet that cannot be reordered is logged and the order is kept.

    ``log``: the run's log rows, written later in one request (default:
    written here).  ``known``: {sheet: store order} read back by this run's
    publish, so a sheet already in order is not read again.  ``layout``:
    the run's settings read at its start (店舗表示順 as the run started,
    like 表示順); ``tabs``: the run's sheet-properties cache."""
    from .store_order import apply_configured_order
    try:
        result = apply_configured_order(
            client, known_orders=known, layout=layout,
            props=(lambda: _sheet_props(client, tabs)) if tabs is not None else None)
    except Exception as exc:
        result = {"configured": None, "warnings": [], "sheets": {},
                  "errors": {LOG_SHEET: f"{type(exc).__name__}: {exc}"}}
    for entry in _store_order_entries(result):
        if log is not None:
            log.append(entry)
            continue
        try:
            append_run_log(client, *entry[:4], shop=entry[4])
        except Exception as exc:  # the prices are already published
            print(f"::warning title=店舗表示順のログ未記録::{entry[3][:200]} ({type(exc).__name__})")
    return result


def _store_order_entries(result: dict) -> list[tuple]:
    """Run-log rows (kind, status, count, detail, shop) of one 店舗表示順
    application."""
    entries = [("warning", 0, f"{w}（前回の表示順を維持）") for w in result["warnings"]]
    for sheet, error in result["errors"].items():
        kept = "" if "移動済み" in error else "（前回の表示順を維持）"
        entries.append(("error", 0, f"{sheet}: {error}{kept}"))
    changed = [sheet for sheet, r in result["sheets"].items() if r["changed"]]
    if changed:
        entries.append(("success", len(changed), f"{'・'.join(changed)} に反映: {result['order']}"))
    return [("店舗表示順", status, count, detail, "全店舗") for status, count, detail in entries]


def log_display_settings(client, result: dict, log_rows: list | None = None) -> int:
    """sort_only (apply-display-order): record the store order, the product
    order of each sheet and any error in 設定・ログ, like publish-all does.
    Returns the exit code (1 if a sheet could not be reordered).  All rows
    are written with one read and one write."""
    sort = result.get("sort") or {}
    entries = _store_order_entries(result["stores"])
    if sort:
        entries += _sort_entries(sort, log_rows)
    entries += [("商品表示順", "success", r.get("moved_rows", 0),
                 f"{sheet}: 「{r.get('order')}」で並べ替え（移動 {r.get('moved_rows', 0)}行、"
                 f"商品 {r.get('products', 0)}）", "全店舗")
                for sheet, r in result.get("products", {}).items()]
    entries += [("商品表示順", "error", 0, f"{sheet}: {error}（並びは前回のまま）", "全店舗")
                for sheet, error in result.get("product_errors", {}).items()]
    try:
        append_run_logs(client, entries)
    except Exception as exc:
        print(f"::warning title=並べ替えのログ未記録::{type(exc).__name__}: {exc}")
    for warning in result["stores"]["warnings"]:
        print(f"::warning::店舗表示順: {warning}")
    for sheet, error in result.get("product_errors", {}).items():
        print(f"::error title=商品表示順 未反映::{sheet}: {error}")
    if sort.get("warning"):
        print(f"::warning title=表示順（M1）が不正::{sort['warning']}")
    return 1 if result["stores"]["errors"] or result.get("product_errors") else 0


def _merged_listings(box_raw, categories) -> list:
    if categories is None:
        return list(box_raw)
    from collectors.extra import merge_raw
    return merge_raw(list(box_raw), categories.raw)


def _collect_categories(client, keys, category_factory, enabled, collected, outcomes,
                        context, now, log_rows=None
                        ) -> tuple[list[ComparisonSpec], dict[str, list[ShopRun]]]:
    """Collect the added categories of every enabled store (never raises).

    Counts are kept per store, category and price group (e.g.
    「ポケカセット/未開封」), compared with the previous logged counts, and a
    drop is only a warning.  A failed category or store leaves the others."""
    if not keys:
        return [], {}
    from collections import Counter
    from .models import PriceGroup
    tabs = {s["properties"]["title"] for s in client.metadata()["sheets"]}
    specs, missing = [], []
    for key in keys:
        spec = SPEC_BY_KEY.get(key)
        if spec is None or spec.key == "box":
            raise ValueError(f"unknown category: {key}")
        (specs if spec.sheet in tabs else missing).append(spec)
    runs = {spec.key: [] for spec in specs}
    runs.update({spec.key: None for spec in missing})  # sheet not created yet
    if not specs:
        return missing, runs
    if category_factory is None:
        from collectors.extra import category_collector as category_factory
    for shop in SHOPS:
        if not enabled.get(shop.shop_id) or not shop.collector or shop.raw_only_reason:
            continue
        got = collected.get(shop.shop_id)
        box = got.get("result") if got else None
        started = now()
        try:
            collector = category_factory(shop.shop_id, box)
            if collector is None:
                continue
            result = collector.collect_with_report()
            if not isinstance(result, CollectionResult):
                raise TypeError(f"collector returned {type(result).__name__}")
        except Exception as exc:  # contained to this store's categories
            result = CollectionResult([], {}, started, {spec.failure_scopes[0]:
                                       f"取得失敗: {type(exc).__name__}: {exc}"
                                       for spec in specs}, [])
        if got is not None:
            got["categories"] = result
        outcome = outcomes[shop.label]
        settings = context[shop.label][0]
        counts: dict[str, int] = {}
        for spec in specs:
            scope = spec.failure_scopes[0]
            records = [r for r in result.records
                       if (r.game_type, r.product_type) == (spec.game, spec.kind)]
            failures = {k: v for k, v in result.failures.items() if k in spec.failure_scopes}
            if records or failures:
                runs[spec.key].append(ShopRun(shop.shop_id, records, failures,
                                              result.fetched_at))
            outcome.category_failures.update({f"{scope}": v for v in failures.values()})
            if failures:
                continue
            headings = {prefix: visible for prefix, _, visible in spec.groups}
            by_group = Counter(r.price_group for r in records if r.price_group)
            for group, prefix in ((PriceGroup.FIRST, "first"), (PriceGroup.SECOND, "second")):
                if prefix in headings:
                    counts[f"{scope}/{headings[prefix]}"] = by_group.get(group, 0)
        outcome.category_counts = counts
        if counts:
            from .sheet_logging import check_count_drop, previous_label_counts
            try:
                previous = previous_label_counts(client, shop.label, log_rows)
                kinds = {spec.failure_scopes[0]: (spec.game, spec.kind) for spec in specs}
                key = lambda label: (shop.label, *kinds[label.split("/")[0]], label)  # noqa: E731
                outcome.warnings += check_count_drop(
                    {key(k): v for k, v in previous.items() if k in counts},
                    {key(k): v for k, v in counts.items()}, settings["threshold"])
            except Exception as exc:  # pragma: no cover - a warning, never fatal
                print(f"::warning title=件数比較::{shop.label}: {exc}")
        if outcome.state == "success" and (outcome.category_failures or outcome.warnings):
            outcome.state = "warning"
    return specs + missing, runs


def _publish_categories(client, specs, category_runs, **publish_kwargs) -> dict[str, dict]:
    """Publish each category sheet on its own; a failure stops only that sheet."""
    results = {}
    for spec in specs:
        runs = category_runs.get(spec.key)
        if runs is None:
            results[spec.key] = {"skipped": "比較シートが未作成（承認後に作成）"}
            continue
        if not runs:
            results[spec.key] = {"skipped": "取得対象の店舗なし"}
            continue
        try:
            results[spec.key] = publish_prices(client, runs, spec, **publish_kwargs)
        except Exception as exc:
            results[spec.key] = {"error": f"{type(exc).__name__}: {exc}"}
    return results


def _save_history(raw_dir: Path, run_info: dict | None, outcomes: dict, collected: dict,
                  enabled: dict, resolution: list | None) -> None:
    """Write this run's price-history rows next to the raw data (artifact).

    Never raises: the history is an addition and must not stop publishing."""
    from . import history
    try:
        info = dict(run_info or {})
        if not info.get("run_id"):
            info["run_id"] = "local-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stores = []
        for shop in SHOPS:
            outcome = outcomes.get(shop.label)
            if outcome is None:
                continue
            got = collected.get(shop.shop_id, {})
            result = got.get("result")
            usable = result is not None and outcome.state != "error"
            if result is None:
                result = got.get("categories")
            stores.append({
                "shop_id": shop.shop_id, "label": shop.label,
                "enabled": enabled.get(shop.shop_id), "state": outcome.state,
                "detail": outcome.detail,
                "warnings": [w.detail for w in outcome.warnings],
                "failures": outcome.failures,
                # A failed store has no observations (「不明」, not 「掲載なし」).
                "listings": _merged_listings(result.raw if usable else [],
                                             got.get("categories")),
                "fetched_at": result.fetched_at.isoformat() if result is not None else "",
                "store_updated_at": result.store_updated_at if result is not None else "",
                "store_updated_text": result.store_updated_text if result is not None else ""})
        history.save_csv(raw_dir, *history.build(info, stores, resolution))
    except Exception as exc:  # pragma: no cover - reported, never fatal
        print(f"::warning title=価格履歴CSV::作成できませんでした: {type(exc).__name__}: {exc}")


def actions_report(result: dict | None, *, error: str = "") -> tuple[str, list[str], list[str]]:
    """Markdown summary, workflow annotations and failed stores of one publish run.

    Nothing here changes what was published: it only makes store failures,
    count-drop warnings and a stopped sheet write visible on the run page."""
    if result is None:
        # Not "every old price is kept": the added category sheets are
        # published apart, and a stop after the BOX write (e.g. its read-back)
        # leaves the new values on the sheet.
        text = (f"## 反映結果\n\n**書き込み停止**：{error}\n\n"
                "止まったシートは前回の価格のまま、または一部だけ更新されています。"
                "止まる前に書き込んだシート（追加カテゴリのシートなど）は反映済みの場合があります。"
                "各シートの最終更新と設定・ログで確認してください。\n")
        return text, [f"::error title=書き込み停止::{error}"], []
    lines = ["## 反映結果", "", "| 店舗 | 状態 | 取得件数 | 有効価格 | 警告・異常 |",
             "| --- | --- | --- | --- | --- |"]
    notes, failed = [], []
    # 有効価格 = prices that entered 最高値 (all sheets); excluded and
    # unmatched listings are counted apart in 件数の内訳.
    breakdown = [("BOX価格比較", (result.get("publish") or {}).get("counts") or {})]
    breakdown += [(SPEC_BY_KEY[k].sheet, v.get("counts") or {})
                  for k, v in (result.get("categories") or {}).items() if k in SPEC_BY_KEY]
    valid_by_store: dict[str, int] = {}
    for _, per_store in breakdown:
        for label, c in per_store.items():
            valid_by_store[label] = valid_by_store.get(label, 0) + c.get("有効価格", 0)
    for label, store in result.get("stores", {}).items():
        state = store["state"]
        counts = "、".join(f"{k} {v}" for k, v in store.get("counts", {}).items())
        problems = list(store.get("warnings", []))
        warned = set(problems)
        problems += [f"件数急減（継続中）{a}" for a in store.get("drop_alerts", [])
                     if not any(a.split("｜", 1)[-1].split(":")[0] in w for w in warned)]
        problems += [f"{k}: {v}" for k, v in store.get("failures", {}).items()]
        if store.get("item_errors"):
            problems.append(f"価格を採用できない商品 {store['item_errors']}件")
        if state == "error":
            problems.insert(0, store.get("detail", ""))
            failed.append(label)
            notes.append(f"::error title={label} 取得失敗::{store.get('detail', '')}（前回価格を保持）")
        elif state == "warning" or store.get("drop_alerts"):
            notes.append(f"::warning title={label} 要確認::{'; '.join(problems)}")
        valid = valid_by_store.get(label, 0) if state not in ("skipped", "error") else ""
        lines.append(f"| {label} | {status_label(state)} | {counts} | {valid} | "
                     f"{'; '.join(p for p in problems if p)} |")
    rows = [(sheet, label, c) for sheet, per_store in breakdown for label, c in per_store.items()]
    if rows:
        lines += ["", "### 件数の内訳", "",
                  "| シート | 店舗 | " + " | ".join(COUNT_KINDS) + " |",
                  "| --- | --- |" + " --- |" * len(COUNT_KINDS)]
        lines += [f"| {sheet} | {label} | " + " | ".join(str(c.get(k, 0)) for k in COUNT_KINDS)
                  + " |" for sheet, label, c in rows]
        lines += ["", "取得＝有効価格＋状態不明＋未照合＋安全上限除外＋その他除外"
                      "（その他：未掲載・買取停止・価格の形式不正・曖昧・重複・比較しない状態）"]
    publish = result.get("publish") or {}
    if publish:
        lines += ["", f"反映：{publish.get('records', 0)}件、商品 {publish.get('products', 0)}、"
                      f"新規商品 {publish.get('new_products', 0)}"]
        if publish.get("stopped"):
            lines.append(f"- 取得OFFの店舗の前回価格 {publish['stopped']}件を参考値（黄色・集計外）にしました")
    sort = result.get("sort") or {}
    if sort.get("warning"):
        lines.append(f"- 表示順：{sort['warning']}")
        notes.append(f"::warning title=表示順（M1）が不正::{sort['warning']}")
    for key in result.get("category_errors") or []:
        lines.append(f"- categories：「{key}」は不明なため実行していません")
        notes.append(f"::error title=categories 指定不正::「{key}」は不明です（pokemon_sets / one_piece_box）")
        failed.append(f"categories:{key}")
    for key, category in (result.get("categories") or {}).items():
        sheet = SPEC_BY_KEY[key].sheet
        if "error" in category:
            lines.append(f"- {sheet}：**反映停止** {category['error']}（BOX価格比較は影響なし）")
            notes.append(f"::error title={sheet} 反映停止::{category['error']}")
            failed.append(sheet)  # the scheduled run fails so the operator is notified
        elif "skipped" in category:
            lines.append(f"- {sheet}：未実施（{category['skipped']}）")
        else:
            lines.append(f"- {sheet}：{category.get('records', 0)}件、"
                         f"商品 {category.get('products', 0)}、新規商品 {category.get('new_products', 0)}")
    if result.get("record_error"):
        # Prices are published; the scheduled run fails so it is noticed (M2).
        lines.append(f"- 設定・ログ：**店舗の状態を記録できませんでした**（価格は反映済み）"
                     f"：{result['record_error']}")
        notes.append(f"::error title=設定・ログ 記録異常::{result['record_error']}")
        failed.append("設定・ログ")
    official = result.get("official") or {}
    if official.get("ran"):
        summary = official.get("summary") or {}
        counts = summary.get("official") or {}
        lines.append(f"- 公式確認：{official.get('state')}（新商品 {counts.get('auto_register', 0)}、"
                     f"登録 {len(official.get('registered') or [])}、要確認 "
                     f"{counts.get('needs_review', 0)}）")
        if official.get("state") == "error":
            notes.append("::warning title=公式確認::失敗または一部失敗（次の定期実行で再試行。"
                         "価格の反映は完了）")
    order = result.get("store_order") or {}
    for warning in order.get("warnings") or []:
        # In the run log once a day (E4); here on every run until fixed.
        lines.append(f"- 店舗表示順：{warning}（前回の表示順を維持）")
    for sheet, error in (order.get("errors") or {}).items():
        lines.append(f"- 店舗表示順：{sheet} {error}")
        notes.append(f"::warning title=店舗表示順 未反映::{sheet}: {error}")
    return "\n".join(lines) + "\n", notes, failed


def report_to_actions(result: dict | None, *, error: str = "") -> list[str]:
    """Write the run summary for GitHub Actions; returns the failed stores."""
    text, notes, failed = actions_report(result, error=error)
    for note in notes:
        print(note.replace("\n", " "))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    return failed


def mark_failed_history(raw_dir: Path) -> None:
    """The publish stopped: record its observations as 「反映失敗」
    (実行モード publish-failed) in the CSV that is appended and kept.
    Never raises: the stop itself is what the job reports."""
    from . import history
    try:
        history.mark_publish_failed(Path(raw_dir) / "history")
    except Exception as exc:  # pragma: no cover - reported, never fatal
        print(f"::warning title=価格履歴CSV::反映失敗の記録ができませんでした: {type(exc).__name__}: {exc}")


def save_history(raw_dir: Path, *, config: str, official_id: str, client_for,
                 required: bool = False, today=None) -> tuple[str, str, dict]:
    """Append this run's history (already saved as CSV in ``raw_dir``).

    Returns (state, detail, result): state is saved / skipped / error.  Any
    failure here is reported; the latest prices were already published."""
    from . import history
    folder = raw_dir / "history"
    if not config.strip():
        detail = "履歴の保存先（HISTORY_SPREADSHEETS）が未設定のため、CSVのみ保存"
        return ("error" if required else "skipped"), detail, {}
    if not (folder / "observations.csv.gz").exists():
        return "error", "この実行の価格履歴CSVがありません", {}
    try:
        result = history.publish(folder, config=config, official_id=official_id,
                                 client_for=client_for, today=today)
    except Exception as exc:
        # The next period's file is still checked, so a failure now does not
        # hide that the next half year (or quarter) is not ready.
        warnings = []
        try:
            observations, runs = history.load_csv(folder)
            warnings = history.upcoming_warnings(
                config, official_id=official_id, client_for=client_for,
                month=history.month_of(runs, observations),
                today=today or datetime.now(timezone.utc))
        except Exception:  # pragma: no cover - the error above is what is reported
            pass
        return "error", f"{type(exc).__name__}: {exc}", {"warnings": warnings}
    detail = (f"{result['file']} / {history.OBS_PREFIX}{result['month']}: "
              f"追記 {result['appended']}行（登録済み {result['already_present']}行）"
              + (f"、容量 {result['cell_ratio']:.1%}" if isinstance(result.get("cell_ratio"), float) else ""))
    return "saved", detail, result


def report_history(state: str, detail: str, result: dict, client=None) -> None:
    """Summary, annotations and the 設定・ログ entry of the history step."""
    label = {"saved": "保存", "skipped": "未設定", "error": "保存失敗"}[state]
    lines = ["", "## 価格履歴", "", f"**{label}**：{detail}"]
    lines += [f"- {w}" for w in result.get("warnings", [])]
    if state == "error":
        lines.append("最新価格の反映は完了しています。履歴は成果物 collected-data の "
                     "history/ から復旧できます（`python3 -m pokemon_box.history`）。")
        print(f"::error title=価格履歴の保存失敗::{detail}")
    elif state == "skipped":
        print(f"::warning title=価格履歴::{detail}")
    for warning in result.get("warnings", []):
        print(f"::warning title=価格履歴::{warning}")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    if client is not None:
        try:
            append_run_log(client, "価格履歴", {"saved": "success"}.get(state, state),
                           result.get("appended", 0),
                           "; ".join([detail, *result.get("warnings", [])]), shop="全店舗")
        except Exception as exc:  # pragma: no cover - visible in the job log
            print("Could not record the history result in 設定・ログ:", exc)


class _Empty:
    raw: list = []


_EMPTY = _Empty()


def _shop_id(label: str) -> str:
    return next(s.shop_id for s in SHOPS if s.label == label)


MODES = ("dry-run", "publish", "migrate-dry-run", "backup", "migrate", "migrate-v2-dry-run",
         "migrate-v2", "migrate-v3-dry-run", "migrate-v3", "restore-dry-run",
         "restore", "add-category-sheets", "add-store-order", "apply-display-order",
         "apply-layout", "add-official-settings")


def migrate_with_backup(client, backup_dir: Path, *, now=None) -> dict:
    """Save and verify a backup, then migrate.  No backup → no migration."""
    from .backup import create_backup, save_backup
    from .migration import migrate, plan

    document = create_backup(client, now=now)  # any read failure stops here
    steps = plan(client)  # refuse an unknown layout before any change
    if not (steps["comparison"] or steps["settings_columns"] or steps["insert_rows"]
            or steps["new_store_rows"]):
        return {"migrated": False, "reason": "already in the multi-store layout"}
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    path = save_backup(document, backup_dir / f"pre-migration-{stamp}.json")
    print(f"backup saved and verified: {path}", file=sys.stderr)
    return {"migrated": True, "backup": str(path), "steps": migrate(client)}


def save_pre_migration_backup(client, backup_dir: Path, *, now=None, source=None) -> Path:
    """Step 1 of a live migration: save a verified backup and stop.

    The workflow uploads the file as an artifact before step 2 runs, so the
    backup is kept outside the runner before the sheet is changed."""
    from .backup import create_backup, save_backup
    from .migration import plan

    plan(client)  # refuse an unknown layout before anything else
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return save_backup(create_backup(client, now=now, source=source),
                       backup_dir / f"pre-migration-{stamp}.json")


def add_category_sheets_from_backup(client, path: Path) -> dict:
    """Add the category sheets only if the saved backup still equals the sheet
    (BOX価格比較, 商品マスタ and 設定・ログ are not changed)."""
    from .backup import BackupError, create_backup, load_backup
    from .category_sheets import add_category_sheets
    from .restore import compare

    backup = load_backup(path)
    before = create_backup(client)["backup"]
    changed = compare(backup, before)
    if changed:
        raise BackupError(f"sheet changed after the backup ({changed[:3]}); take a new backup")
    result = add_category_sheets(client)
    if compare(backup, create_backup(client)["backup"]):
        raise RuntimeError("the three existing sheets changed while adding category sheets")
    return {"backup": str(path), **result}


def add_store_order_from_backup(client, path: Path) -> dict:
    """Add the 店舗表示順 column (設定・ログ K, or L in the new layout) with the current order, only
    if the saved backup still equals the sheets.  Nothing else changes."""
    from .backup import BackupError, create_backup, load_backup
    from .restore import compare
    from .store_order import REQUESTED_ORDER, add_store_order_setting

    backup = load_backup(path)
    changed = compare(backup, create_backup(client)["backup"])
    if changed:
        raise BackupError(f"sheet changed after the backup ({changed[:3]}); take a new backup")
    # Initial values approved by the operator: ホムラ1 北斎2 マサイ3 ラウンジ4
    # メゾン5 番長6 だるま長野7.  Columns move at the next publish or sort_only.
    result = add_store_order_setting(client, REQUESTED_ORDER)
    after = create_backup(client)["backup"]
    allowed = {f"{LOG_SHEET}: values"}
    if result.get("columns_added"):  # only the empty columns appended at the right edge
        allowed.add(f"{LOG_SHEET}: column_count")
        expected = backup["sheets"][LOG_SHEET]["column_count"] + result["columns_added"]
        if after["sheets"][LOG_SHEET]["column_count"] != expected:
            raise RuntimeError(f"{LOG_SHEET} column count after adding the settings is "
                               f"{after['sheets'][LOG_SHEET]['column_count']}, expected {expected}")
    other = [p for p in compare(backup, after) if p not in allowed]
    from .store_order import STORE_ORDER_COLUMN
    # The 店舗表示順 column: K in the old layout, L (right of 取得状態) in the new one.
    order_column = result.get("column_index", STORE_ORDER_COLUMN)

    def without_k(rows):
        return [[v for c, v in enumerate(row) if c != order_column] for row in rows]
    if compare({"sheets": {LOG_SHEET: {**backup["sheets"][LOG_SHEET],
                                       "values": without_k(backup["sheets"][LOG_SHEET]["values"])}}},
               {"sheets": {LOG_SHEET: {**after["sheets"][LOG_SHEET],
                                       "values": without_k(after["sheets"][LOG_SHEET]["values"])}}}):
        other.append(f"{LOG_SHEET}: cells outside 店舗表示順")
    if other:
        raise RuntimeError(f"unexpected change while adding 店舗表示順: {other}")
    return {"backup": str(path), **result}


def add_official_settings_from_backup(client, path: Path) -> dict:
    """Add whichever of the 新商品検知 / 商品マスタ自動登録 / 自動登録の承認
    settings 設定・ログ row 1 lacks (``official_check.add_settings``: existing
    settings and their values are kept), only if the saved backup still equals
    the sheets.  Afterwards every difference from the backup must be one the
    step reported — the cells it wrote, the empty columns it appended, the
    copied 表示順 dropdowns it removed — or the run fails, naming the cells."""
    from .backup import BackupError, create_backup, load_backup
    from .official_check import add_settings
    from .restore import compare

    backup = load_backup(path)
    if compare(backup, create_backup(client)["backup"]):
        raise BackupError("sheet changed after the backup; take a new backup")
    result = add_settings(client)
    after = create_backup(client)["backup"]
    unexpected = settings_change_problems(backup, after, result)
    if unexpected:
        raise RuntimeError(f"unexpected change while adding the settings: {unexpected}")
    return {"backup": str(path), **result}


def settings_change_problems(backup: dict, after: dict, result: dict) -> list[str]:
    """Differences between ``backup`` and ``after`` that ``add_settings`` did
    not report, as cell addresses (e.g. 「設定・ログ!N1 入力規則」)."""
    from .restore import compare
    from .sheet_schema import column_letter
    before_log, after_log = backup["sheets"][LOG_SHEET], after["sheets"][LOG_SHEET]
    # The cells the step wrote may differ only to exactly what it wrote.
    written = {int(k.split(",")[1]): v for k, v in result.get("written", {}).items()}
    formula_cells = set(before_log["formulas"]) | set(after_log["formulas"])
    problems = []
    rows = max(len(before_log["values"]), len(after_log["values"]))
    for r in range(rows):
        old = before_log["values"][r] if r < len(before_log["values"]) else []
        new = after_log["values"][r] if r < len(after_log["values"]) else []
        for c in range(max(len(old), len(new))):
            o = old[c] if c < len(old) else ""
            n = new[c] if c < len(new) else ""
            if f"{r},{c}" in formula_cells:
                continue  # computed values may change; the formulas are compared below
            if r == 0 and c in written:
                if str(n) != str(written[c]):
                    problems.append(f"{LOG_SHEET}!{column_letter(c)}{r + 1} 値 {n!r}"
                                    f"（書き込んだ値 {written[c]!r} と違う）")
                continue
            if str(o) != str(n):
                problems.append(f"{LOG_SHEET}!{column_letter(c)}{r + 1} 値 {o!r}→{n!r}")
    cleared = set(result.get("validation_cleared_keys", []))
    old_v, new_v = before_log["data_validation"], after_log["data_validation"]
    for key in sorted(set(old_v) | set(new_v)):
        if old_v.get(key) == new_v.get(key):
            continue
        if key in cleared and key not in new_v:
            continue  # a copied 表示順 dropdown the step removed
        r, c = map(int, key.split(","))
        problems.append(f"{LOG_SHEET}!{column_letter(c)}{r + 1} 入力規則")
    expected_cols = before_log["column_count"] + result.get("columns_added", 0)
    if after_log["column_count"] != expected_cols:
        problems.append(f"{LOG_SHEET} 列数 {after_log['column_count']}（想定 {expected_cols}）")
    same = {"values": [], "data_validation": {}, "column_count": 0, "formulas": {}}
    rest = compare({"sheets": {**backup["sheets"], LOG_SHEET: {**before_log, **same}}},
                   {"sheets": {**after["sheets"], LOG_SHEET: {**after_log, **same}}})
    if before_log["formulas"] != after_log["formulas"]:
        rest.append(f"{LOG_SHEET}: formulas")
    return problems + rest


def migrate_from_backup(client, path: Path) -> dict:
    """Step 2: migrate only if the saved backup still equals the sheet."""
    from .backup import BackupError, create_backup, load_backup
    from .migration import migrate
    from .restore import compare

    backup = load_backup(path)
    changed = compare(backup, create_backup(client)["backup"])
    if changed:
        raise BackupError(f"sheet changed after the backup ({changed[:3]}); take a new backup")
    return {"migrated": True, "backup": str(path), "source": backup.get("source", {}),
            "steps": migrate(client)}


def migrate_v2_from_backup(client, path: Path) -> dict:
    """Layout v1 → v2 of the comparison sheets, only if the saved backup
    (taken by the workflow just before, already uploaded) still equals the
    sheets.  Nothing is changed when every sheet is already v2."""
    from .backup import BackupError, create_backup, load_backup
    from .migration_v2 import migrate as migrate_v2
    from .restore import compare

    backup = load_backup(path)
    current = create_backup(client)["backup"]
    if backup.get("target") and current.get("target") and backup["target"] != current["target"]:
        raise BackupError("the backup was taken from a different spreadsheet; take a new backup")
    changed = compare(backup, current)
    if changed:
        raise BackupError(f"sheet changed after the backup ({changed[:3]}); take a new backup")
    steps = migrate_v2(client)
    return {"migrated": bool(steps["changes"]), "backup": str(path),
            "source": backup.get("source", {}),
            "sheets": {s: {k: v for k, v in step.items() if k != "headers_after"}
                       for s, step in steps["sheets"].items()}}



def migrate_v3_from_backup(client, path: Path) -> dict:
    """Layout v2 → v3 (the appended, hidden 7日前価格 columns) of the
    comparison sheets, only if the saved backup (taken by the workflow just
    before, already uploaded) still equals the sheets.  Nothing is changed
    when every sheet is already v3."""
    from .backup import BackupError, create_backup, load_backup
    from .migration_v3 import migrate as migrate_v3
    from .restore import compare

    backup = load_backup(path)
    current = create_backup(client)["backup"]
    if backup.get("target") and current.get("target") and backup["target"] != current["target"]:
        raise BackupError("the backup was taken from a different spreadsheet; take a new backup")
    changed = compare(backup, current)
    if changed:
        raise BackupError(f"sheet changed after the backup ({changed[:3]}); take a new backup")
    steps = migrate_v3(client)
    return {"migrated": bool(steps["changes"]), "backup": str(path),
            "source": backup.get("source", {}),
            "sheets": {s: {k: v for k, v in step.items() if k != "new_headings"}
                       for s, step in steps["sheets"].items()}}


def _print_restore_plan(steps: dict) -> None:
    shown = {k: v for k, v in steps.items() if k != "_plans"}
    shown["changes_total"] = len(steps["changes"])
    shown["changes"] = steps["changes"][:200]
    lost = steps.get("blank_heading_values", [])
    shown["blank_heading_values_total"] = sum(item["filled_cells"] for item in lost)
    print(json.dumps(shown, ensure_ascii=False, indent=2, default=str))
    for item in lost:  # counts and positions only, never a value
        print(f"::warning title=復元で消える値::{item['sheet']} の {item['column']} 列は見出しが空欄で、"
              f"{item['filled_cells']} 個の値が入っています（バックアップには保存されないため、"
              f"復元すると{item['action']}され戻せません）。当店買取の数式を戻すか、値を別の場所へ"
              "退避してから復元してください。")


def main() -> int:
    """GitHub Actions entry point; credentials come from the environment."""
    parser = argparse.ArgumentParser(description="Collect enabled stores and publish")
    parser.add_argument("--mode", choices=MODES, required=True)
    parser.add_argument("--only", help="comma-separated shop_ids (default: all enabled)")
    parser.add_argument("--backup-dir", type=Path, default=Path("backups"),
                        help="where migrate/restore save verified backups")
    parser.add_argument("--backup", type=Path, help="backup file for restore modes")
    parser.add_argument("--discard-changes", action="store_true",
                        help="restore even though cells changed after the backup")
    parser.add_argument("--enable", default="masai,lounge",
                        help="dry-run: stores switched ON in the in-memory copy only")
    parser.add_argument("--report", type=Path, default=Path("dry-run-report/report.json"))
    parser.add_argument("--raw-dir", type=Path, default=Path("collected-data"),
                        help="dry-run/publish: save collected raw data here before matching")
    parser.add_argument("--fail-on-store-error", action="store_true",
                        help="publish: exit 1 after publishing if a store failed (scheduled runs)")
    parser.add_argument("--require-history", action="store_true",
                        help="publish: an unset history destination is an error (scheduled runs)")
    parser.add_argument("--categories", default=os.environ.get("CATEGORIES", ""),
                        help="dry-run/publish: added comparison sheets to collect and publish "
                             "(pokemon_sets,one_piece_box; default none = BOX only)")
    parser.add_argument("--official-check", choices=("off", "auto", "force", "preview"),
                        default="off",
                        help="publish: daily official-site check (auto = scheduled runs, once "
                             "per JST day from 09:00; force = now; both need 新商品検知 ON); "
                             "dry-run: preview = run the check now whatever the switches say "
                             "and print the registration plan (never writes 商品マスタ)")
    args = parser.parse_args()
    if args.official_check == "preview" and args.mode != "dry-run":
        parser.error("--official-check preview is only for --mode dry-run")
    if args.mode == "dry-run" and args.official_check in ("auto", "force"):
        parser.error("dry-run: use --official-check preview (nothing is written)")
    from .backup import BackupError, load_backup
    from .memory_sheets import MemorySheets
    from .migration import migrate, plan
    from .restore import plan_restore, restore
    from .sheets import SheetsClient

    live = SheetsClient(os.environ["SPREADSHEET_ID"].strip(), os.environ["ACCESS_TOKEN"])
    only = tuple(args.only.split(",")) if args.only else None
    categories = tuple(x.strip() for x in args.categories.split(",") if x.strip())
    if args.mode in ("restore-dry-run", "restore"):
        if not args.backup:
            parser.error("--backup is required for restore modes")
        document = json.loads(args.backup.read_text(encoding="utf-8"))
        load_backup(args.backup)  # verify before anything else
        if args.mode == "restore-dry-run":
            _print_restore_plan(plan_restore(live, document))
            return 0
        result = restore(live, document, discard_changes=args.discard_changes,
                         pre_restore_dir=args.backup_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    if args.mode == "backup":
        from .backup import run_source
        try:
            path = save_pre_migration_backup(live, args.backup_dir, source=run_source())
        except BackupError as exc:
            print(f"backup failed; migration must not start: {exc}", file=sys.stderr)
            return 2
        print(f"backup saved and verified: {path}")
        return 0
    if args.mode == "add-category-sheets":
        if not args.backup:
            parser.error("--backup (from --mode backup, already uploaded) is required")
        try:
            result = add_category_sheets_from_backup(live, args.backup)
        except BackupError as exc:
            print(f"category sheets not added: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "add-store-order":
        if not args.backup:
            parser.error("--backup (from --mode backup, already uploaded) is required")
        try:
            result = add_store_order_from_backup(live, args.backup)
        except BackupError as exc:
            print(f"店舗表示順 not added: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "apply-display-order":
        from .store_order import apply_display_settings
        result = apply_display_settings(live)
        code = log_display_settings(live, result)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return code
    if args.mode == "apply-layout":
        # 表示調整: column widths and wrapping only; no prices, no values.
        from .layout import apply_layout
        result = apply_layout(live)
        append_run_log(live, "表示調整", "success", result["requests"],
                       "列幅・折り返しを初期値に設定（価格は取得していない）", shop="全店舗")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "add-official-settings":
        if not args.backup:
            parser.error("--backup (from --mode backup, already uploaded) is required")
        try:
            result = add_official_settings_from_backup(live, args.backup)
        except BackupError as exc:
            print(f"新商品検知の設定 not added: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "migrate":
        if not args.backup:
            parser.error("--backup (from --mode backup, already uploaded) is required")
        try:
            result = migrate_from_backup(live, args.backup)
        except BackupError as exc:
            print(f"migration not started: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "migrate-v2-dry-run":
        # Read-only: the workbook is read once and migrated in memory.
        from .migration_v2 import rehearse as rehearse_v2
        print(json.dumps(rehearse_v2(live), ensure_ascii=False, indent=2, default=str))
        return 0
    if args.mode == "migrate-v2":
        if not args.backup:
            parser.error("--backup (from --mode backup, already uploaded) is required")
        try:
            result = migrate_v2_from_backup(live, args.backup)
        except BackupError as exc:
            print(f"migration v2 not started: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "migrate-v3-dry-run":
        # Read-only: the workbook is read once and migrated in memory.
        from .migration_v3 import rehearse as rehearse_v3
        print(json.dumps(rehearse_v3(live), ensure_ascii=False, indent=2, default=str))
        return 0
    if args.mode == "migrate-v3":
        if not args.backup:
            parser.error("--backup (from --mode backup, already uploaded) is required")
        try:
            result = migrate_v3_from_backup(live, args.backup)
        except BackupError as exc:
            print(f"migration v3 not started: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "publish":
        from .backup import run_source
        from . import schedule_timing
        info = {**run_source(), "mode": "publish"}
        # Scheduled runs only: 予定枠・開始遅延・処理時間 (no extra request).
        timing = schedule_timing.timing_from_env()
        token = os.environ["ACCESS_TOKEN"]

        def keep_history():
            # The run's history CSV is written before the 設定・ログ entries, so
            # it is saved even when a later sheet write stops the run.
            state, detail, saved = save_history(
                args.raw_dir, config=os.environ.get("HISTORY_SPREADSHEETS", ""),
                official_id=live.spreadsheet_id, required=args.require_history,
                client_for=lambda sheet_id: SheetsClient(sheet_id, token))
            try:
                report_history(state, detail, saved, live)
            except Exception as exc:
                print(f"::warning title=価格履歴の記録未完了::{state}: {detail} ({type(exc).__name__})")
            return state

        try:
            from .seven_day import reader_from_env
            # Read-only: the history files are only read here (also on a
            # temporary copy, where HISTORY_SPREADSHEETS — the append
            # target — is empty and nothing is appended).
            reader = reader_from_env(os.environ, official_id=live.spreadsheet_id, token=token)
            result = run_all(live, only=only, raw_dir=args.raw_dir, run_info=info,
                             categories=categories, official_check=args.official_check,
                             timing=timing, seven_day_reader=reader)
        except Exception as exc:  # the sheet write stopped: the job fails
            report_to_actions(None, error=f"{type(exc).__name__}: {exc}")
            mark_failed_history(args.raw_dir)
            keep_history()
            if timing is not None and "record" not in timing:  # stopped before the log write
                _schedule_entry(timing, None, datetime.now(timezone.utc), "停止")
            schedule_timing.report((timing or {}).get("record"),
                                   finished_at=datetime.now(timezone.utc),
                                   final_result="書き込み停止（ジョブ失敗）")
            raise
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        if result.get("skipped"):
            return 0  # nothing fetched: no history, no store result to report
        failed = report_to_actions(result)
        state = keep_history()
        code = 0
        if args.fail_on_store_error and failed:
            print(f"::error title=店舗・カテゴリの取得失敗::{'、'.join(failed)}（他店舗は反映済み）")
            code = 1
        problems = (["店舗・カテゴリの取得失敗"] if code else []) + \
            (["価格履歴の保存失敗"] if state == "error" else [])
        record = (timing or {}).get("record")
        schedule_timing.report(record, finished_at=datetime.now(timezone.utc), final_result=(
            (record or {}).get("result", "") + (f"／ジョブ失敗：{'、'.join(problems)}" if problems else "")))
        return 1 if state == "error" else code
    if args.mode == "dry-run":
        from .dry_run import rehearse
        enable = tuple(x for x in args.enable.split(",") if x)
        from .backup import run_source
        report = rehearse(live, enable=enable, raw_dir=args.raw_dir,
                          run_info={**run_source(), "mode": "dry-run"},
                          categories=categories,
                          official_check=args.official_check)  # writes nothing live
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                               encoding="utf-8")
        brief = {k: v for k, v in report.items() if k not in ("after_migration", "publish")}
        brief["after_migration"] = {k: v for k, v in report["after_migration"].items()
                                    if k != "all_headings"}
        brief["publish"] = report["publish"]
        print(json.dumps(brief, ensure_ascii=False, indent=2, default=str))
        if "official_check" in report:
            from .official_check import preview_markdown
            text = preview_markdown(report["official_check"] or {})
            print(text)
            path = os.environ.get("GITHUB_STEP_SUMMARY")
            if path:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(text)
        return 0
    memory = MemorySheets.from_client(live)  # nothing below writes to the live sheet
    print("migration plan:", json.dumps(plan(memory), ensure_ascii=False))
    migrate(memory)
    return 0


if __name__ == "__main__":
    sys.exit(main())
