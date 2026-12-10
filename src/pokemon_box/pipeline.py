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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from collectors.common import CollectionResult

from .export import ShopRun, publish_prices
from .models import FetchStatus
from .sheet_logging import (append_run_log, check_count_drop, read_layout,
                            store_settings, update_store_status)
from .shops import SHOPS, Shop


@dataclass
class StoreOutcome:
    label: str
    state: str                      # skipped / error / success / warning
    detail: str = ""
    counts: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    item_errors: list = field(default_factory=list)


def run_all(client, *, only: tuple[str, ...] | None = None,
            factory: Callable[[Shop], object] = lambda shop: shop.load_collector(),
            now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> dict:
    layout = read_layout(client)
    runs: list[ShopRun] = []
    outcomes: dict[str, StoreOutcome] = {}
    context = {}
    for shop in SHOPS:
        if only is not None and shop.shop_id not in only:
            continue
        try:
            settings = store_settings(layout, shop.label)
        except ValueError as exc:
            outcomes[shop.label] = StoreOutcome(shop.label, "error", f"設定不正: {exc}")
            continue
        if not settings["enabled"]:
            outcomes[shop.label] = StoreOutcome(shop.label, "skipped", "取得OFF")
            continue
        if not shop.collector:
            outcomes[shop.label] = StoreOutcome(shop.label, "skipped", f"保留: {shop.hold_reason}")
            continue
        started = now()
        try:
            result = factory(shop).collect_with_report()
            if not isinstance(result, CollectionResult):
                raise TypeError(f"collector returned {type(result).__name__}")
            warnings = check_count_drop(settings["counts"], result.counts,
                                        settings["threshold"], shop.label)
            item_errors = [r for r in result.records if r.status == FetchStatus.ERROR]
        except Exception as exc:  # one store's crash never stops the others
            reason = f"取得失敗: {type(exc).__name__}: {exc}"
            outcomes[shop.label] = StoreOutcome(shop.label, "error", reason)
            context[shop.label] = (settings, None)
            runs.append(ShopRun(shop.shop_id, [], {"シュリンクあり": reason,
                                                   "シュリンクなし": reason}, started))
            continue
        state = "warning" if warnings or result.failures or item_errors else "success"
        outcomes[shop.label] = StoreOutcome(shop.label, state, counts=result.counts,
                                            failures=result.failures, warnings=warnings,
                                            item_errors=item_errors)
        context[shop.label] = (settings, result.fetched_at)
        if result.records or result.failures:
            runs.append(ShopRun(shop.shop_id, result.records, result.failures,
                                result.fetched_at))

    summary = None
    if runs:
        try:
            summary = publish_prices(client, runs)
        except Exception as exc:
            kind = ("商品照合エラー" if "identity" in str(exc) or "master" in str(exc)
                    else "書き込み停止")
            try:
                append_run_log(client, kind, "error", 0, str(exc), shop="全店舗")
            except Exception as log_error:  # pragma: no cover - logged to stdout
                print("Could not record failure in 設定・ログ:", log_error)
            raise

    for label, reason in (summary or {}).get("store_errors", {}).items():
        outcome = outcomes[label]
        outcome.state, outcome.detail = "error", reason
        context[label] = (context[label][0], None)  # nothing of it was published
    for label, outcome in outcomes.items():
        if label not in context:
            if outcome.state == "error":  # e.g. an invalid settings row
                append_run_log(client, "設定異常", "error", 0, outcome.detail, shop=label)
            continue
        settings, fetched_at = context[label]
        complete = {k: v for k, v in outcome.counts.items() if k not in outcome.failures}
        warning_text = "; ".join(w.detail for w in outcome.warnings)
        error_text = "; ".join([outcome.detail] if outcome.state == "error" else
                               [f"{k}: {v}" for k, v in outcome.failures.items()])
        update_store_status(client, settings, complete, fetched_at, outcome.state,
                            warning=warning_text, error=error_text)
        if outcome.state == "error":
            append_run_log(client, "取得失敗", "error", 0, outcome.detail, shop=label)
            continue
        total = sum(outcome.counts.values())
        append_run_log(client, "全件取得", outcome.state, total,
                       f"件数 {outcome.counts}", shop=label)
        for w in outcome.warnings:
            append_run_log(client, "件数急減", "warning", w.current, w.detail, shop=label)
        for category, reason in outcome.failures.items():
            append_run_log(client, "取得異常", "error", outcome.counts.get(category, 0),
                           f"{label}/pokemon/box/{category}: {reason}", shop=label)
        for record in outcome.item_errors[:20]:
            append_run_log(client, "商品取得異常", "error", 1,
                           f"{record.raw_name}/{record.raw_condition}: 価格形式不正", shop=label)
    return {"publish": summary,
            "stores": {label: {"state": o.state, "detail": o.detail, "counts": o.counts,
                               "failures": o.failures,
                               "warnings": [w.detail for w in o.warnings],
                               "item_errors": len(o.item_errors)}
                       for label, o in outcomes.items()}}


def main() -> int:
    """GitHub Actions entry point; credentials come from the environment."""
    parser = argparse.ArgumentParser(description="Collect enabled stores and publish")
    parser.add_argument("--mode", choices=("dry-run", "publish", "migrate-dry-run", "migrate"),
                        required=True)
    parser.add_argument("--only", help="comma-separated shop_ids (default: all enabled)")
    args = parser.parse_args()
    from .memory_sheets import MemorySheets
    from .migration import migrate, plan
    from .sheets import SheetsClient

    live = SheetsClient(os.environ["SPREADSHEET_ID"].strip(), os.environ["ACCESS_TOKEN"])
    only = tuple(args.only.split(",")) if args.only else None
    if args.mode == "migrate":
        print(json.dumps(migrate(live), ensure_ascii=False, indent=2))
        return 0
    if args.mode == "publish":
        print(json.dumps(run_all(live, only=only), ensure_ascii=False, indent=2, default=str))
        return 0
    memory = MemorySheets.from_client(live)  # nothing below writes to the live sheet
    print("migration plan:", json.dumps(plan(memory), ensure_ascii=False))
    migrate(memory)
    if args.mode == "dry-run":
        result = run_all(memory, only=only)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
