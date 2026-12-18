"""Sheets API request budget of the scheduled publish-all run.

A recording client counts every request (reads: metadata, values.get,
values:batchGet, spreadsheets.get with grid data; writes: everything else),
labels it with the step that made it, and replays the run on a simulated
clock (API latency, collection time, and the 60 reads/minute quota with the
client's own 15/30/60 s resend).  ``python3 tests/test_api_calls.py`` prints
the table used in the report."""
import inspect
from datetime import timedelta
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from collectors.common import CollectionResult, RawListing, TARGET_BOX
from pokemon_box import pipeline
from pokemon_box.models import make_record
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_schema import SPECS
from pokemon_box.store_order import REQUESTED_ORDER, add_store_order_setting, apply_configured_order

from test_category_sheets import URL, op_rec, set_rec
from test_history import FakeHistorySheet
from test_multi_shop import T1, T2
from test_store_order import five_sheets, set_numbers

READS = {"metadata", "get_values", "get_structure", "batch_get_values"}
WRITES = {"batch_update_values", "update_values", "append_values", "batch_update",
          "format_number_columns"}
READ_LATENCY, WRITE_LATENCY = 0.5, 1.0     # seconds per request (typical Sheets API)
BOX_COLLECT, CATEGORY_COLLECT = 30.0, 20.0  # seconds of store access per store
QUOTA = 60                                  # read requests per minute per user
HISTORY_ID = "HISTORY_2026H2_ID_0123456789abcdef"

# Step labels: the innermost matching function on the call stack wins.
STEPS = (("run_check", "公式確認"), ("report_history", "履歴結果ログ"), ("append_run_logs", "設定・ログ書き込み"), ("append_run_log", "設定・ログ書き込み"),
         ("write_run_records", "設定・ログ書き込み"), ("update_store_status", "設定・ログ書き込み"),
         ("append", "履歴保存"),
         ("apply_configured_order", "店舗表示順"), ("sort_comparison", "並べ替え"),
         ("publish_prices", "価格反映"), ("previous_label_counts", "前回件数"),
         ("_collect_categories", "カテゴリ取得"), ("read_layout", "設定読込"),
         ("run_all", "設定読込"))


class Clock:
    def __init__(self):
        self.now = 0.0
        self.reads: list[float] = []
        self.rate_limited = 0

    def read(self):
        for wait in (15, 30, 60, None):
            if sum(1 for t in self.reads if t > self.now - 60) < QUOTA:
                break
            self.rate_limited += 1
            if wait is None:
                raise RuntimeError("Sheets API HTTP 429 (simulated, gave up)")
            self.now += wait
        self.reads.append(self.now)
        self.now += READ_LATENCY


class Recorder:
    """Wraps a client; every API method call is one request."""

    def __init__(self, inner, calls: list, clock: Clock, book: str):
        self._inner, self._calls, self._clock, self._book = inner, calls, clock, book

    def _record(self, method):
        frames = [f.function for f in inspect.stack()[2:40]]
        step = next((label for fn, label in STEPS if fn in frames), "その他")
        spec = next((f.frame.f_locals["spec"].sheet for f in inspect.stack()[2:40]
                     if f.function in ("publish_prices", "sort_comparison")
                     and hasattr(f.frame.f_locals.get("spec"), "sheet")), "")
        kind = "read" if method in READS else "write"
        if kind == "read":
            self._clock.read()
        else:
            self._clock.now += WRITE_LATENCY
        self._calls.append({"book": self._book, "method": method, "kind": kind, "step": step,
                            "sheet": spec, "t": self._clock.now})

    def batch_get_values(self, ranges, render="UNFORMATTED_VALUE"):
        self._record("batch_get_values")
        if hasattr(self._inner, "batch_get_values"):
            return self._inner.batch_get_values(ranges, render)
        return [self._inner.get_values(r, render) if render != "UNFORMATTED_VALUE"
                else self._inner.get_values(r) for r in ranges]

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in READS | WRITES:
            return attr

        def call(*args, **kwargs):
            self._record(name)
            return attr(*args, **kwargs)
        return call


class Timed:
    """A collector that takes ``seconds`` of simulated store access."""

    def __init__(self, result, clock, seconds):
        self.result, self.clock, self.seconds = result, clock, seconds

    def collect_with_report(self):
        self.clock.now += self.seconds
        return self.result


ON = ("homura", "hokusai", "masai", "lounge")  # production: SNS stores OFF


def box_result(shop, at, names=("ブラックボルト",)):
    label = "未開封" if shop == "lounge" else "シュリンクあり"
    records = [make_record(shop_id=shop, raw_name=name, game_type="pokemon",
                           product_type="box", raw_condition=label, price=19100,
                           fetched_at=at, source_url=URL) for name in names]
    raw = [RawListing(shop, name, 19100, label, URL, at, TARGET_BOX,
                      price_group="first", status="success") for name in names]
    n = len(names)
    counts = {label: n} if shop == "lounge" else {"シュリンクあり": n, "シュリンクなし": 0}
    return CollectionResult(records, counts, at, {}, raw)


def category_result(shop, at, extra=False):
    tape = "テープ付き" if shop == "masai" else "テープ付"
    records = [set_rec(shop, "スペシャルBOX ヒロシマ", 9000, at),
               op_rec(shop, "OP-13", tape, 30000, at)]
    if extra:  # new titles that the 商品名順 sort moves above the existing rows
        records += [set_rec(shop, "アアア スペシャルBOX", 8000, at),
                    make_record(shop_id=shop, raw_name="0001【OP-01】", product_name="OP-01",
                                game_type="one_piece", product_type="box", raw_condition=tape,
                                price=50000, fetched_at=at, source_url=URL)]
    return CollectionResult(records, {}, at, {}, [])


def scenario(formulas=False):
    """The official five sheets, 4 stores ON, 店舗表示順 set and already applied."""
    client = five_sheets()
    add_store_order_setting(client)
    set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
    apply_configured_order(client)
    # Layout v2 with the operator's 当店買取 array formulas in place: any
    # GitHub write into their rows 2.. would be recorded as a collision.
    from test_v2_layout import with_formulas
    return with_formulas(client) if formulas else client


OFFICIAL_SECONDS = 15.0  # ≈6 official-site requests 2–3 s apart (no Sheets access)


def official_fetchers(clock):
    """Synthetic daily official check: one upcoming ONE PIECE booster (auto)."""
    rec = {"official_name": "ブースターパック 架空【OP-90】", "short_name": "架空【OP-90】",
           "game": "one_piece", "product_type": "box", "category": "one_piece_box",
           "series_code": "OP-90", "release_date": "2027-03-01", "release_date_status": "確定",
           "official_url": "https://official.example/products/op90.html", "scope": "in_scope"}

    def one_piece(master, names):
        clock.now += OFFICIAL_SECONDS / 2
        return {"ok": True, "error": None, "fetch": {"ok": True},
                "detection": {"new": [{"record": rec, "registration": {"action": "auto"}}],
                              "known": [], "ambiguous": [], "excluded": []}}

    def pokemon(master, names):
        clock.now += OFFICIAL_SECONDS / 2
        return {"status": "ok", "errors": [], "policy": {}}
    return {"one_piece": one_piece, "pokemon": pokemon}


def turn_on_official_check(client):
    from pokemon_box.official_check import add_settings
    row1 = client.grids["設定・ログ"][0]
    if row1[0] == "店舗" and client.column_counts["設定・ログ"] <= 21:
        # The official old-layout sheet: 26 columns, its private area from V1.
        client.column_counts["設定・ログ"] = 26
        row1 += [""] * (22 - len(row1))
        row1[21] = "当店買取設定"
    add_settings(client)
    row = client.grids["設定・ログ"][0]
    for heading in ("新商品検知", "商品マスタ自動登録"):
        row[row.index(heading) + 1] = "ON"


def publish_all(client, history_sheet, clock, calls, tmp, at, run_id, extra=False,
                official=False):
    """What ``main --mode publish`` does with CATEGORIES=pokemon_sets,one_piece_box
    (scheduled: ``--official-check auto``)."""
    live = Recorder(client, calls, clock, "公式")
    raw_dir = Path(tmp) / run_id
    names = ("ブラックボルト", "アアア拡張パック") if extra else ("ブラックボルト",)
    run_all(live, factory=lambda shop: Timed(box_result(shop.shop_id, at, names), clock,
                                             BOX_COLLECT),
            categories=("pokemon_sets", "one_piece_box"),
            category_factory=lambda shop_id, box: Timed(category_result(shop_id, at, extra),
                                                        clock, CATEGORY_COLLECT),
            now=lambda: at, raw_dir=raw_dir,
            run_info={"run_id": run_id, "run_attempt": "1", "mode": "publish"},
            official_check="auto", official_fetchers=official_fetchers(clock) if official else {})
    history_client = Recorder(history_sheet, calls, clock, "履歴")
    state, detail, saved = pipeline.save_history(
        raw_dir, config=json.dumps({"2026下期": HISTORY_ID}), official_id="official",
        client_for=lambda _: history_client, required=True)
    pipeline.report_history(state, detail, saved, live)
    return state


VARIANTS = {
    "normal": "通常（行の並べ替え・店舗表示順の変更なし）",
    "sort_moves": "新商品あり・表示順=商品名順（3シートとも行が移動）",
    "order_change": "店舗表示順を変更した直後（3シートとも列を移動）",
    "official_check": "1日1回の公式確認の実行（新商品1件を商品マスタに登録、比較シートに行追加）",
    "official_done": "公式確認ON・本日実施済みの通常実行（追加の読み取りなし）",
}


def measure(variant: str = "normal", layout: str = "old") -> dict:
    """``layout``: "old" (official sheet today) or "new" (stage-6 設定・ログ)."""
    client = scenario(formulas=True)
    if layout == "new":
        from new_layout import new_layout
        new_layout(client)
    history_sheet = FakeHistorySheet()
    with tempfile.TemporaryDirectory() as tmp:
        # The first run creates the month sheets; the second is measured.
        if variant.startswith("official"):
            turn_on_official_check(client)
        publish_all(client, history_sheet, Clock(), [], tmp, T1, "100",
                    official=variant == "official_done")
        if variant == "sort_moves":
            row = client.grids["設定・ログ"][0]
            row[row.index("表示順") + 1] = "商品名順"
        elif variant == "order_change":
            set_numbers(client, {s: n for n, s in enumerate(reversed(REQUESTED_ORDER), start=1)})
        # Each scheduled run is a new process: nothing remembered of 設定・ログ.
        from pokemon_box.settings_layout import _forget
        _forget(client)
        calls, clock = [], Clock()
        at = T2
        if variant == "official_done":
            at = T1 + timedelta(hours=3)   # later the same day: the check is done
        elif variant == "official_check":
            at = T2 + timedelta(hours=1)   # 09:00 JST, nothing checked yet today
        state = publish_all(client, history_sheet, clock, calls, tmp, at, "101",
                            extra=variant == "sort_moves", official=variant.startswith("official"))
    reads = [c for c in calls if c["kind"] == "read"]
    times = [c["t"] for c in reads]
    window = max(sum(1 for u in times if t - 60 < u <= t) for t in times)
    first_publish = next(c["t"] for c in calls if c["step"] == "価格反映")
    burst = [c for c in calls if c["t"] >= first_publish]
    steps = Counter((c["step"], c["sheet"], c["kind"]) for c in calls)
    return {"reads": len(reads), "writes": len(calls) - len(reads), "max_reads_60s": window,
            "publish_burst_reads": sum(c["kind"] == "read" for c in burst),
            "publish_burst_seconds": round(calls[-1]["t"] - first_publish, 1),
            "run_seconds": round(clock.now, 1), "rate_limited": clock.rate_limited,
            "history": state, "steps": steps, "calls": calls, "client": client}


def table(result: dict) -> str:
    rows = {}
    for (step, sheet, kind), n in result["steps"].items():
        key = f"{step}{'（' + sheet + '）' if sheet else ''}"
        rows.setdefault(key, {"read": 0, "write": 0})[kind] += n
    order = {label: n for n, (_, label) in enumerate(STEPS)}
    lines = ["| 工程 | 読み取り | 書き込み |", "| --- | ---: | ---: |"]
    for key in sorted(rows, key=lambda k: (order.get(k.split("（")[0], 99), k)):
        lines.append(f"| {key} | {rows[key]['read']} | {rows[key]['write']} |")
    lines.append(f"| **合計** | **{result['reads']}** | **{result['writes']}** |")
    lines.append("")
    lines.append(f"- 任意の60秒間の最大読み取り数: {result['max_reads_60s']}")
    lines.append(f"- 価格反映開始以降の読み取り: {result['publish_burst_reads']}"
                 f"（{result['publish_burst_seconds']}秒）")
    lines.append(f"- 429（模擬）: {result['rate_limited']}回、模擬実行時間: {result['run_seconds']}秒")
    return "\n".join(lines)


# Two different limits (docs/sheet_design.md, 「Sheets API の上限」):
#
# - Google's real quota (Sheets API, per Google Cloud project): 300 read
#   requests per minute per project and 60 per minute per user per project;
#   the same again for writes.  All runs use one service account, so the
#   per-user 60 reads / 60 writes per minute is the one that applies (the
#   history workbook counts too: same account).  Over it, Google answers
#   429 and the client waits 15/30/60 s and sends again (SheetsClient).
#   ``QUOTA`` above simulates it.
# - The project's own cap (below): what this repository allows itself, far
#   under Google's quota so that a manual run, a retry or the operator's own
#   tools never push a scheduled run into 429.  A failing test here means
#   the code got more expensive, not that Google would refuse it.
#
# Fixed budget for the scheduled run (4 stores ON, BOX + 2 categories,
# history saved), the same in the old and the new 設定・ログ layout.  Raise
# it only with a reason.  Measured 2026-12-13 before the batching: 68 reads
# in total, 60 in one minute (one simulated 429).  The daily official check
# adds 3 reads on its run only (商品マスタ before the official fetch, again
# right before writing, and the read-back).
# 2026-12-18 (layout check, then optimised): each read of 設定・ログ first
# checks A1 (+F1:K1) so that neither layout is mistaken for the other; the
# run's 店舗表示順 comes from its first settings read, sheet properties are
# read once for the stamps and the store order, and moved sheets' format
# rules in one request.  Measured as a new process (nothing remembered):
# was 24/27/34/28/24 reads with up to 30 in one minute, now 22/25/29/26/22
# with up to 25, in both layouts.
READ_BUDGET = {"normal": 22, "sort_moves": 25, "order_change": 29,
               "official_check": 26, "official_done": 22}
WINDOW_BUDGET = 25


class PublishAllBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = {variant: measure(variant) for variant in VARIANTS}

    def test_the_run_completes_and_saves_history(self):
        for variant, result in self.results.items():
            self.assertEqual(result["history"], "saved", variant)
            self.assertEqual(result["rate_limited"], 0, variant)

    def test_read_requests_stay_within_the_budget(self):
        for variant, result in self.results.items():
            self.assertLessEqual(result["reads"], READ_BUDGET[variant], table(result))
            self.assertLessEqual(result["max_reads_60s"], WINDOW_BUDGET, table(result))

    def test_the_new_settings_layout_stays_within_the_same_budget(self):
        for variant in ("normal", "order_change"):
            result = measure(variant, layout="new")
            self.assertEqual((result["history"], result["rate_limited"]), ("saved", 0), variant)
            self.assertLessEqual(result["reads"], READ_BUDGET[variant], table(result))
            self.assertLessEqual(result["max_reads_60s"], WINDOW_BUDGET, table(result))

    def test_the_project_cap_is_under_googles_per_user_quota(self):
        self.assertLess(WINDOW_BUDGET, QUOTA)

    def test_the_official_check_costs_reads_only_on_its_run(self):
        check, done, normal = (self.results[v] for v in ("official_check", "official_done", "normal"))
        official = [c for c in check["calls"] if c["step"] == "公式確認"]
        self.assertEqual(sum(c["kind"] == "read" for c in official), 3, table(check))
        # +1 more: the new row moves in ワンピBOX価格比較 (sort read-back).
        self.assertLessEqual(check["reads"] - normal["reads"], 4, table(check))
        self.assertEqual(done["reads"], normal["reads"], table(done))
        master_writes = [c for c in check["calls"] if c["step"] == "公式確認" and c["kind"] == "write"]
        self.assertEqual(len(master_writes), 1)
        grid = check["client"].grids["商品マスタ"]
        self.assertEqual(sum(1 for r in grid if "op-90" in r), 1)

    def test_no_write_ever_lands_in_a_sheet_owned_formula_column(self):
        for variant, result in self.results.items():
            self.assertEqual(result["client"].spill_collisions, [], variant)

    def test_the_variants_did_what_they_measure(self):
        moved = [c for c in self.results["sort_moves"]["calls"]
                 if c["step"] == "並べ替え" and c["method"] == "batch_update_values"]
        self.assertEqual({c["sheet"] for c in moved}, {spec.sheet for spec in SPECS})
        client = self.results["order_change"]["client"]
        order = tuple(reversed(REQUESTED_ORDER))
        for spec in SPECS:
            self.assertEqual(client.grids[spec.sheet][0], spec.headers_for(order), spec.sheet)

    def test_every_sheet_is_read_back_after_each_value_write(self):
        for variant, result in self.results.items():
            calls = result["calls"]
            for spec in SPECS:
                writes = [n for n, c in enumerate(calls)
                          if c["sheet"] == spec.sheet and c["method"] == "batch_update_values"]
                self.assertTrue(writes, spec.sheet)
                for n in writes:
                    after = calls[n + 1]
                    self.assertEqual((after["kind"], after["sheet"]), ("read", spec.sheet),
                                     f"{variant}: {spec.sheet}")

    def test_store_order_moves_are_read_and_checked_before_and_after(self):
        calls = [c for c in self.results["order_change"]["calls"] if c["step"] == "店舗表示順"]
        moves = [n for n, c in enumerate(calls) if c["method"] == "batch_update"]
        self.assertEqual(len(moves), len(SPECS))
        for n in moves:
            self.assertEqual(calls[n - 1]["method"], "get_values")          # before
            self.assertEqual(calls[n + 1]["method"], "get_values")          # after
        # The format rules of every moved sheet: one read after the last move.
        self.assertEqual([c["method"] for c in calls[moves[-1] + 1:]],
                         ["get_values", "get_structure"])


if __name__ == "__main__":
    for variant, label in VARIANTS.items():
        print(f"### {label}\n")
        print(table(measure(variant)) + "\n")
