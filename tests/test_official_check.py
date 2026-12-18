"""Daily official check inside publish-all: switches, once per JST day,
registration into 商品マスタ, review rows in the run log, failure isolation,
backup/restore.  Official sites are never accessed (synthetic fetchers with
made-up names, codes and URLs)."""
import unittest
from datetime import datetime, timedelta, timezone

from pokemon_box import official_check as oc
from pokemon_box.backup import create_backup
from pokemon_box.export import product_id
from pokemon_box.pipeline import run_all
from pokemon_box.restore import plan_restore, restore
from pokemon_box.sheet_schema import LOG_HEADERS, MASTER_COLUMNS, ONE_PIECE_SPEC, header_index

from test_api_calls import box_result, category_result, scenario

AT = datetime(2026, 12, 13, 0, 7, tzinfo=timezone.utc)      # 09:07 JST
EARLY = datetime(2026, 12, 12, 23, 30, tzinfo=timezone.utc)  # 08:30 JST
OP_URL = "https://official.example/products/{}.html"
LOG = "設定・ログ"


def op_record(code, name, date="2027-02-27", action="auto", reason="これから発売"):
    return {"official_name": f"ブースターパック {name}【{code}】", "short_name": f"{name}【{code}】",
            "game": "one_piece", "product_type": "box", "category": "one_piece_box",
            "series_code": code, "release_date": date, "release_date_status": "確定",
            "jan_code": None, "official_url": OP_URL.format(code.lower().replace("-", "")),
            "first_seen": "2026-12-13T09:08:00+09:00", "last_checked": "2026-12-13T09:08:00+09:00",
            "raw_category_label": "ブースター", "scope": "in_scope"}


def one_piece_result(*entries, ok=True):
    """The shape of official_onepiece.daily_check."""
    new = [{"record": rec, "registration": {"action": action, "reason": reason}}
           for rec, action, reason in entries]
    return {"ok": ok, "error": None if ok else "取得失敗（1ページ目）: URLError", "requests": 3,
            "fetch": {"ok": ok, "records": [e["record"] for e in new]},
            "detection": {"new": new, "known": [], "ambiguous": [], "excluded": []}}


def pokemon_result(*records, status="ok"):
    """The shape of official_pokemon.run_check(mode="daily")."""
    policy = {k: [] for k in ("auto_register", "review", "store_listed", "official_only",
                              "known", "out_of_scope")}
    for rec in records:
        policy[rec["policy"]].append(rec)
    return {"status": status, "errors": [] if status == "ok" else [{"message": "HTTP 503"}],
            "requests": 3, "policy": policy}


def poke_set(name, date, policy, reason=""):
    return {"official_name": f"スペシャルセット「{name}」", "short_name": f"{name} スペシャルセット",
            "game": "pokemon", "product_type": "スペシャルセット", "category": "pokemon_sets",
            "series_code": None, "release_date": date, "release_date_status": "確定",
            "jan_code": None, "official_url": f"https://official.example/poke/{len(name)}{date}",
            "first_seen": "2026-12-13T09:08:00+09:00", "raw_category_label": "その他の商品",
            "policy": policy, "policy_reason": reason}


def fetchers(op=None, poke=None, calls=None):
    def wrap(key, result):
        def fetch(master, names):
            if calls is not None:
                calls.append((key, len(master), tuple(names)))
            if isinstance(result, Exception):
                raise result
            return result(master) if callable(result) else result
        return fetch
    return {"one_piece": wrap("one_piece", op if op is not None else one_piece_result()),
            "pokemon": wrap("pokemon", poke if poke is not None else pokemon_result())}


def mark_private_area(client, log="設定・ログ"):
    """The official sheet's 当店買取設定 marker at V1 (columns right of U are private)."""
    row = client.grids[log][0]
    row += [""] * (22 - len(row))
    row[21] = "当店買取設定"
    return client


def setup(detect="ON", register="ON", approval=""):
    client = scenario()
    client.column_counts[LOG] = 26
    mark_private_area(client, LOG)
    oc.add_settings(client)
    row = client.grids[LOG][0]
    row[row.index(oc.DETECT_HEADER) + 1] = detect
    row[row.index(oc.REGISTER_HEADER) + 1] = register
    row[row.index(oc.APPROVAL_HEADER) + 1] = approval
    return client


def publish(client, at=AT, mode="auto", fetch=None):
    return run_all(client, factory=lambda shop: _Fixed(box_result(shop.shop_id, at)),
                   categories=("pokemon_sets", "one_piece_box"),
                   category_factory=lambda shop_id, box: _Fixed(category_result(shop_id, at)),
                   now=lambda: at, official_check=mode,
                   official_fetchers=fetch if fetch is not None else fetchers())


class _Fixed:
    def __init__(self, result):
        self.result = result

    def collect_with_report(self):
        return self.result


def log_rows(client, kind=None):
    grid = client.grids[LOG]
    start = next(n for n, r in enumerate(grid) if r[:6] == LOG_HEADERS) + 1
    rows = [(list(r) + [""] * 6)[:6] for r in grid[start:] if any(r)]
    return [r for r in rows if kind is None or r[2] == kind]


def master_by_id(client):
    grid = client.grids["商品マスタ"]
    idx = header_index(grid[0], MASTER_COLUMNS)
    return {r[idx["product_id"]]: dict(zip(MASTER_COLUMNS, [r[idx[k]] if idx[k] < len(r) else ""
                                                            for k in MASTER_COLUMNS]))
            for r in grid[1:] if len(r) > idx["product_id"] and r[idx["product_id"]]}


OP19 = product_id("one_piece", "box", "op-19")


class SwitchTest(unittest.TestCase):
    def test_exact_on_off_and_warnings(self):
        row = ["表示順", "商品名順", "新商品検知", "ON", "商品マスタ自動登録", "OFF"]
        sw = oc.switches(row)
        self.assertEqual((sw.detect, sw.register, sw.warnings), (True, False, []))
        for bad in ("on", " ON", "はい", "", "ＯＮ"):
            sw = oc.switches(["新商品検知", bad, "商品マスタ自動登録", bad])
            self.assertEqual((sw.detect, sw.register), (False, False), bad)
            self.assertEqual(len(sw.warnings), 2, bad)
        sw = oc.switches(["表示順", "商品名順"])  # not set up yet: OFF, no warning
        self.assertEqual((sw.detect, sw.register, sw.warnings), (False, False, []))
        sw = oc.switches(["新商品検知", "ON", "新商品検知", "ON"])
        self.assertFalse(sw.detect)
        self.assertIn("2つ", sw.warnings[0])

    def test_approval_list(self):
        sw = oc.switches(["自動登録の承認", "PEB-01、PRB"])
        self.assertEqual(sw.approved, ["PEB-01", "PRB"])
        self.assertEqual(sw.warnings, [])
        sw = oc.switches(["自動登録の承認", "PEB-01, ？？"])
        self.assertEqual(sw.approved, ["PEB-01"])
        self.assertTrue(sw.warnings)


class OncePerDayTest(unittest.TestCase):
    def rows(self, *entries):
        return [["店舗"], [], LOG_HEADERS[:], *entries]

    def test_due(self):
        self.assertEqual(oc.is_due(self.rows(), EARLY, "auto")[0], False)   # before 09:00 JST
        self.assertEqual(oc.is_due(self.rows(), AT, "auto")[0], True)
        self.assertEqual(oc.is_due(self.rows(), AT, "off")[0], False)
        done = ["2026-12-13 09:08", "公式サイト", "公式確認", "success", 0, "…"]
        failed = ["2026-12-13 09:08", "公式サイト", "公式確認", "error", 0, "…"]
        yesterday = ["2026-12-12 09:08", "公式サイト", "公式確認", "success", 0, "…"]
        self.assertEqual(oc.is_due(self.rows(done), AT + timedelta(hours=3), "auto")[0], False)
        self.assertEqual(oc.is_due(self.rows(failed), AT + timedelta(hours=3), "auto")[0], True)
        self.assertEqual(oc.is_due(self.rows(yesterday), AT, "auto")[0], True)
        self.assertEqual(oc.is_due(self.rows(done), AT, "force")[0], True)
        self.assertEqual(oc.last_success(self.rows(yesterday, done, failed)), "2026-12-13 09:08")


class PublishWithCheckTest(unittest.TestCase):
    def test_new_product_registered_and_shown_blank_in_its_sheet(self):
        client = setup()
        calls = []
        result = publish(client, fetch=fetchers(one_piece_result(
            (op_record("OP-19", "応答"), "auto", "これから発売")), calls=calls))
        self.assertEqual(result["official"]["state"], "success")
        self.assertEqual(result["official"]["registered"], [OP19])
        row = master_by_id(client)[OP19]
        self.assertEqual((row["display_name"], row["registration_status"], row["normalized_name"]),
                         ("応答【OP-19】", "確定", "op-19"))
        self.assertIsInstance(row["release_date"], int)
        self.assertIn("公式発売日 2027/02/27", row["notes"])
        # The comparison sheet has the product, with blank prices (never 0).
        grid = client.grids[ONE_PIECE_SPEC.sheet]
        idx = header_index(grid[0], ONE_PIECE_SPEC.columns)
        (op19,) = [r for r in grid[1:] if len(r) > idx["product_id"] and r[idx["product_id"]] == OP19]
        prices = [op19[i] for k, i in idx.items() if k.endswith(("_price", "_highest"))]
        self.assertTrue(prices)
        self.assertTrue(all(p == "" for p in prices), prices)
        # Prices of the stores were published as usual.
        self.assertEqual(result["categories"]["one_piece_box"].get("error"), None)
        # Run log: the review surface and the day's success marker.
        (new,) = log_rows(client, oc.NEW_KIND)
        self.assertEqual((new[1], new[3]), (oc.OFFICIAL_SHOP, "success"))
        for part in ("商品名: 応答【OP-19】", "商品区分: ワンピースBOX", "公式URL: https://official",
                     f"自動登録結果: 登録済み（{OP19}）", "要確認理由: なし"):
            self.assertIn(part, new[5])
        (check,) = log_rows(client, oc.CHECK_KIND)
        self.assertEqual(check[3], "success")
        # The fetchers got the master rows and this run's store listing names.
        self.assertEqual([c[0] for c in calls], ["pokemon", "one_piece"])

        # Later the same day: not due, nothing fetched, nothing logged again.
        calls.clear()
        later = publish(client, at=AT + timedelta(hours=3), fetch=fetchers(calls=calls))
        self.assertFalse(later["official"]["ran"])
        self.assertEqual(calls, [])
        self.assertEqual(len(log_rows(client, oc.CHECK_KIND)), 1)

    def test_refetch_adds_no_duplicates_and_review_rows_are_not_repeated(self):
        client = setup()
        recent = (op_record("OP-18", "最近", "2026-11-20"), "review", "発売済み（120日以内）")
        fetch = fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""), recent))
        publish(client, fetch=fetch)
        master = master_by_id(client)
        reviews = log_rows(client, oc.REVIEW_KIND)
        self.assertEqual(len(reviews), 1)
        self.assertIn("発売済み（120日以内）", reviews[0][5])
        # Forced again (and the next day): no new 商品マスタ row, no repeated review row.
        fetch = fetchers(lambda m: one_piece_result(*[
            (r, "none" if r["series_code"] == "OP-19" else a, why)
            for r, a, why in ((op_record("OP-19", "応答"), "auto", ""), recent)]))
        again = publish(client, at=AT + timedelta(hours=1), mode="force", fetch=fetch)
        self.assertEqual(again["official"]["registered"], [])
        self.assertEqual(master_by_id(client), master)
        self.assertEqual(len(log_rows(client, oc.REVIEW_KIND)), 1)
        self.assertEqual(len(log_rows(client, oc.NEW_KIND)), 1)
        summary = log_rows(client, oc.CHECK_KIND)[-1][5]
        self.assertIn("記録済み 1", summary)

    def test_auto_register_off_reports_only(self):
        client = setup(register="OFF")
        before = master_by_id(client)
        result = publish(client, fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        self.assertEqual(master_by_id(client), before)
        self.assertEqual(result["official"]["registered"], [])
        (new,) = log_rows(client, oc.NEW_KIND)
        self.assertIn("自動登録OFFのため未登録", new[5])
        self.assertEqual(log_rows(client, oc.CHECK_KIND)[0][3], "success")

    def test_detection_off_never_fetches(self):
        client = setup(detect="OFF")
        calls = []
        result = publish(client, fetch=fetchers(calls=calls))
        self.assertEqual(calls, [])
        self.assertFalse(result["official"]["ran"])
        self.assertEqual(log_rows(client, oc.CHECK_KIND), [])

    def test_invalid_switch_is_off_with_a_warning(self):
        client = setup(detect="on")
        calls = []
        publish(client, fetch=fetchers(calls=calls))
        self.assertEqual(calls, [])
        warnings = [r for r in log_rows(client, oc.SETTINGS_KIND) if "新商品検知" in r[5]]
        self.assertEqual(warnings[0][3], "warning")

    def test_new_series_is_registered_only_after_approval(self):
        peb = (op_record("PEB-01", "夢"), "review", "新しい型番系列（PEB）の最初の商品")
        client = setup()
        publish(client, fetch=fetchers(one_piece_result(peb)))
        self.assertNotIn(product_id("one_piece", "box", "peb-01"), master_by_id(client))
        self.assertIn("新しい型番系列", log_rows(client, oc.REVIEW_KIND)[0][5])
        client = setup(approval="PEB-01")
        result = publish(client, fetch=fetchers(one_piece_result(peb)))
        self.assertEqual(result["official"]["registered"], [product_id("one_piece", "box", "peb-01")])

    def test_pokemon_policy_past_products_never_reach_the_review_list(self):
        client = setup()
        recs = pokemon_result(poke_set("ミライ", "2027-01-16", "auto_register"),
                              poke_set("サイキン", "2026-11-01", "review", "発売から120日以内"),
                              poke_set("ムカシ", "2026-09-01", "official_only", "公式情報のみ"))
        result = publish(client, fetch=fetchers(poke=recs))
        pid = product_id("pokemon", "special_set", "ミライ スペシャルセット")
        self.assertEqual(result["official"]["registered"], [pid])
        details = " ".join(r[5] for r in log_rows(client))
        self.assertIn("サイキン", details)
        self.assertNotIn("ムカシ スペシャルセット", details.split("｜旧商品")[0])
        self.assertNotIn(product_id("pokemon", "special_set", "ムカシ スペシャルセット"),
                         master_by_id(client))


class FailureIsolationTest(unittest.TestCase):
    def test_official_failure_never_stops_prices_and_is_retried(self):
        client = setup()
        result = publish(client, fetch=fetchers(op=RuntimeError("network down"),
                                                poke=pokemon_result(status="error")))
        self.assertTrue(result["publish"]["records"] > 0)
        self.assertNotIn("error", result["categories"]["one_piece_box"])
        (check,) = log_rows(client, oc.CHECK_KIND)
        self.assertEqual(check[3], "error")
        self.assertIn("次の定期実行で再試行", check[5])
        # The next scheduled run of the same day tries again.
        calls = []
        retry = publish(client, at=AT + timedelta(hours=3), fetch=fetchers(
            one_piece_result((op_record("OP-19", "応答"), "auto", "")), calls=calls))
        self.assertTrue(retry["official"]["ran"])
        self.assertEqual(retry["official"]["registered"], [OP19])

    def test_partial_pokemon_fetch_registers_nothing_from_it(self):
        client = setup()
        recs = pokemon_result(poke_set("ミライ", "2027-01-16", "auto_register"), status="partial")
        result = publish(client, fetch=fetchers(poke=recs))
        self.assertEqual(result["official"]["registered"], [])
        self.assertIn("取得が不完全", log_rows(client, oc.REVIEW_KIND)[0][5])
        self.assertEqual(log_rows(client, oc.CHECK_KIND)[0][3], "error")

    def test_approval_never_registers_from_an_incomplete_fetch(self):
        rec = op_record("ZZ-01", "架空")
        client = setup(approval="ZZ")
        failed = one_piece_result((rec, "review", "新しい型番系列（ZZ）の最初の商品"), ok=False)
        result = publish(client, fetch=fetchers(op=failed))
        self.assertEqual(result["official"]["registered"], [])
        self.assertIn("取得が不完全", log_rows(client, oc.REVIEW_KIND)[0][5])
        # The same record from a complete list is registered by the approval.
        ok = one_piece_result((rec, "review", "新しい型番系列（ZZ）の最初の商品"))
        again = publish(client, at=AT + timedelta(hours=3), fetch=fetchers(op=ok))
        self.assertEqual(again["official"]["registered"], [product_id("one_piece", "box", "zz-01")])

    def test_master_write_failure_is_logged_and_prices_published(self):
        client = setup()
        def failing(range_a1, values, insert="INSERT_ROWS"):
            raise RuntimeError("simulated 商品マスタ write error")
        client.append_values = failing
        result = publish(client, fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        self.assertEqual(result["official"]["registered"], [])
        self.assertNotIn(OP19, master_by_id(client))
        self.assertTrue(result["publish"]["records"] > 0)
        (new,) = log_rows(client, oc.NEW_KIND)
        self.assertIn("登録失敗", new[5])
        self.assertNotIn("simulated", new[5])
        self.assertIn("simulated", log_rows(client, oc.CHECK_KIND)[0][5])
        self.assertEqual(log_rows(client, oc.CHECK_KIND)[0][3], "error")
        # Retried and failing again: the review row is not repeated.
        publish(client, at=AT + timedelta(hours=3),
                fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        self.assertEqual(len(log_rows(client, oc.NEW_KIND)), 1)
        self.assertEqual(len(log_rows(client, oc.CHECK_KIND)), 2)

    def test_a_row_inserted_while_writing_is_never_overwritten(self):
        client = setup()
        before = master_by_id(client)
        original = client.append_values

        def racing(range_a1, values, insert="INSERT_ROWS"):
            grid = client.grids["商品マスタ"]
            idx = header_index(grid[0], MASTER_COLUMNS)
            row = list(grid[1])
            row[idx["product_id"]] = product_id("pokemon", "box", "てにゅうりょく")
            row[idx["normalized_name"]], row[idx["display_name"]] = "てにゅうりょく", "手入力"
            grid.insert(1, row)  # staff inserts a row at the top during the write
            return original(range_a1, values, insert)
        client.append_values = racing
        result = publish(client, fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        after = master_by_id(client)
        self.assertEqual(set(before) - set(after), set())
        self.assertIn(OP19, after)
        self.assertEqual(result["official"]["registered"], [OP19])
        self.assertEqual(client.row_counts["商品マスタ"], 1000)  # grid size unchanged

    def test_alias_update_follows_a_moved_row_and_never_beats_a_hand_edit(self):
        header = list(MASTER_COLUMNS.values())
        cols = header_index(header, MASTER_COLUMNS)
        def r(pid, aliases):
            row = [""] * len(header)
            row[cols["product_id"]], row[cols["aliases"]] = pid, aliases
            return row
        plan_ = {"alias_updates": [{"product_id": "p1", "before": "a", "after": "a\nb",
                                    "row_number": 2},
                                   {"product_id": "p2", "before": "", "after": "c", "row_number": 3}]}
        rows = [header, r("new", ""), r("p1", "a"), r("p2", "手入力")]  # moved down; p2 edited
        (u,) = oc._located_updates(plan_, rows, cols)
        self.assertEqual(u["writes"][0]["range"], f"'商品マスタ'!D3")

    def test_blank_row_inside_the_master_stops_only_the_registration(self):
        client = setup()
        client.grids["商品マスタ"].insert(2, [])
        result = publish(client, fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        self.assertEqual(result["official"]["registered"], [])
        self.assertNotIn(OP19, master_by_id(client))
        self.assertTrue(result["publish"]["records"] > 0)
        self.assertIn("空行", log_rows(client, oc.CHECK_KIND)[0][5])

    def test_manual_master_edit_during_the_check_is_kept(self):
        client = setup()
        staff = ["手入力の商品", "ポケカBOX", "", "", "要確認", "スタッフが追加",
                 product_id("pokemon", "box", "手入力の商品"), "手入力の商品", "pokemon", "box", "", ""]

        def while_fetching(master):
            client.grids["商品マスタ"].append(list(staff))  # typed while the sites were read
            return one_piece_result((op_record("OP-19", "応答"), "auto", ""))
        publish(client, fetch=fetchers(while_fetching))
        rows = client.grids["商品マスタ"]
        self.assertIn(staff, [list(r[:len(staff)]) for r in rows])
        self.assertIn(OP19, master_by_id(client))
        ids = [r[6] for r in rows[1:] if len(r) > 6 and r[6]]
        self.assertEqual(len(ids), len(set(ids)))
        # Existing IDs untouched.
        self.assertEqual(rows.index([r for r in rows if r[:1] == ["手入力の商品"]][0]),
                         len(rows) - 2)


class LogTrimTest(unittest.TestCase):
    def test_day_marker_and_new_product_rows_outlive_old_warnings(self):
        from pokemon_box.sheet_logging import _retained_log
        logs = [["2026-12-10 09:07", "全店舗", "件数急減", "warning", 0, f"w{n}"] for n in range(900)]
        logs += [["2026-12-13 09:07", "公式サイト", "新商品", "success", 1, "OP-19"],
                 ["2026-12-13 09:07", "公式サイト", "公式確認", "success", 0, "ok"]]
        logs += [["2026-12-13 09:07", "全店舗", "全件取得", "success", 1, f"r{n}"] for n in range(80)]
        kept = _retained_log(logs, 880)
        self.assertIn(["2026-12-13 09:07", "公式サイト", "公式確認", "success", 0, "ok"], kept)
        self.assertIn(["2026-12-13 09:07", "公式サイト", "新商品", "success", 1, "OP-19"], kept)
        self.assertEqual(len(kept), 880)


class BackupRestoreTest(unittest.TestCase):
    def test_restore_after_registration_removes_only_after_review(self):
        client = setup()
        backup = create_backup(client)
        publish(client, fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        steps = plan_restore(client, backup)
        cells = [c for c in steps["changes"] if c["sheet"] == "商品マスタ"]
        self.assertTrue(any(c["current"] == OP19 for c in cells))
        with self.assertRaises(Exception):
            restore(client, backup)  # changes exist: refused without discard
        restore(client, backup, discard_changes=True)
        self.assertNotIn(OP19, master_by_id(client))
        trim = lambda row: [v for v in row[:20]] + [""] * (20 - len(row[:20]))  # noqa: E731
        self.assertEqual(trim(client.grids[LOG][0]), trim(backup["backup"]["sheets"][LOG]["values"][0]))

    def test_backup_before_the_settings_still_restores(self):
        client = scenario()
        client.column_counts[LOG] = 26
        mark_private_area(client, LOG)
        backup = create_backup(client)
        oc.add_settings(client)
        steps = plan_restore(client, backup)
        self.assertEqual({c["cell"] for c in steps["changes"]},
                         {"O1", "P1", "Q1", "R1", "S1"})
        restore(client, backup, discard_changes=True)
        self.assertNotIn(oc.DETECT_HEADER, client.grids[LOG][0])

    def test_switch_or_approval_changed_after_the_backup_is_a_change_not_a_mapping_error(self):
        for heading, value, cell in ((oc.DETECT_HEADER, "ON", "P1"), (oc.REGISTER_HEADER, "ON", "R1"),
                                     (oc.APPROVAL_HEADER, "EB", "T1")):
            client = setup(detect="OFF", register="OFF")
            backup = create_backup(client)
            row = client.grids[LOG][0]
            row[row.index(heading) + 1] = value
            self.assertIn(cell, {c["cell"] for c in plan_restore(client, backup)["changes"]})

    def test_add_settings_is_idempotent_and_refuses_occupied_cells(self):
        client = scenario()
        client.column_counts[LOG] = 26
        self.assertTrue(oc.add_settings(client)["added"])
        self.assertFalse(oc.add_settings(client)["added"])
        client = scenario()
        client.column_counts[LOG] = 26
        client.grids[LOG][3] += [""] * (20 - len(client.grids[LOG][3]))
        client.grids[LOG][3][15] = "メモ"
        with self.assertRaises(ValueError):
            oc.add_settings(client)

    def test_add_settings_widens_a_13_column_log_without_moving_anything(self):
        """Production 設定・ログ ends at M (13 columns): the settings need O..T."""
        client = scenario()
        client.column_counts[LOG] = 13
        before = [list(r) for r in client.grids[LOG]]
        backup = create_backup(client)
        result = oc.add_settings(client)
        self.assertTrue(result["added"])
        self.assertEqual(result["columns_added"], 7)
        self.assertEqual(client.column_counts[LOG], 20)
        row = client.grids[LOG][0]
        self.assertEqual(row[14:20], [oc.DETECT_HEADER, "OFF", oc.REGISTER_HEADER, "OFF",
                                      oc.APPROVAL_HEADER, ""][:len(row[14:20])])
        for r, old in enumerate(before):
            self.assertEqual(client.grids[LOG][r][:len(old)], old)
        self.assertFalse(oc.add_settings(client)["added"])  # idempotent
        plan_restore(client, backup)  # the earlier backup still maps (no RestoreError)

    def test_add_official_settings_mode_on_a_13_column_log(self):
        """The production failure (run #60): the whole mode, backup included."""
        import tempfile
        from pathlib import Path
        from pokemon_box.pipeline import add_official_settings_from_backup, save_pre_migration_backup
        client = scenario()
        client.column_counts[LOG] = 13
        with tempfile.TemporaryDirectory() as tmp:
            path = save_pre_migration_backup(client, Path(tmp))
            result = add_official_settings_from_backup(client, path)
        self.assertTrue(result["added"])
        self.assertEqual(client.column_counts[LOG], 20)
        sw = oc.switches(client.grids[LOG][0])
        self.assertFalse(sw.detect or sw.register or sw.approved or sw.warnings)


if __name__ == "__main__":
    unittest.main()


class PreviewTest(unittest.TestCase):
    """--mode dry-run --official-check preview: the check now, whatever the
    switches say, never writing 商品マスタ; the plan is shown as a table."""
    FETCH = staticmethod(lambda: fetchers(one_piece_result(
        (op_record("OP-19", "応答"), "auto", "これから発売"),
        (op_record("PEB-01", "夢", "2026-12-03"), "review", "新しい型番系列（PEB）の最初の商品"))))

    def test_preview_runs_with_detection_off_and_never_writes_the_master(self):
        client = setup(detect="OFF", register="ON")
        before = [list(r) for r in client.grids["商品マスタ"]]
        result = publish(client, mode="preview", fetch=self.FETCH())
        check = result["official"]
        self.assertTrue(check["ran"])
        self.assertEqual(check["registered"], [])
        self.assertEqual(client.grids["商品マスタ"], before)
        self.assertEqual(check["summary"]["switches"][oc.DETECT_HEADER], "OFF")
        self.assertEqual(check["summary"]["switches"][oc.REGISTER_HEADER], "ON")
        plan = {r["商品名"]: r for r in check["summary"]["plan"]}
        self.assertEqual(plan["応答【OP-19】"]["判定"], "自動登録する")
        self.assertEqual(plan["夢【PEB-01】"]["判定"], "要確認")
        self.assertIn("新しい型番系列", plan["夢【PEB-01】"]["理由"])
        self.assertEqual(check["summary"]["would_register"], [OP19])
        text = oc.preview_markdown(check)
        self.assertIn("| 判定 | 商品名 |", text)
        self.assertIn("| 自動登録する | 応答【OP-19】 | ワンピースBOX | OP-19 | 2027-02-27 |", text)
        self.assertIn("商品マスタには書き込まない", text)

    def test_dry_run_preview_reads_the_live_sheet_no_more_than_a_plain_dry_run(self):
        from pokemon_box.dry_run import rehearse

        def run(mode):
            live = setup(detect="OFF", register="ON")
            live.requests.clear()
            live.writes.clear()
            snapshot = live.snapshot()
            reads = []
            for name in ("get_values", "batch_get_values", "metadata"):
                method = getattr(live, name)
                setattr(live, name, lambda *a, _m=method, _n=name, **k: (reads.append(_n), _m(*a, **k))[1])
            report = rehearse(live, enable=(),
                              factory=lambda shop: _Fixed(box_result(shop.shop_id, AT)),
                              official_check=mode, official_fetchers=self.FETCH())
            self.assertEqual((live.writes, live.requests), ([], []))
            self.assertEqual(live.snapshot(), snapshot)
            return report, reads

        plain, plain_reads = run("off")
        preview, preview_reads = run("preview")
        self.assertNotIn("official_check", plain)
        self.assertTrue(plain_reads)
        self.assertEqual(len(preview_reads), len(plain_reads))
        rows = preview["official_check"]["summary"]["plan"]
        self.assertIn("応答【OP-19】", [r["商品名"] for r in rows])
        with self.assertRaises(ValueError):
            rehearse(setup(), official_check="force")

    def test_preview_is_refused_outside_dry_run(self):
        import sys
        from unittest import mock
        from pokemon_box import pipeline
        with mock.patch.object(sys, "argv", ["pipeline", "--mode", "publish",
                                             "--official-check", "preview"]), \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            pipeline.main()
        with mock.patch.object(sys, "argv", ["pipeline", "--mode", "dry-run",
                                             "--official-check", "force"]), \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            pipeline.main()
