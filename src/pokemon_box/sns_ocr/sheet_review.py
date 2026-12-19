"""確認・承認と投稿情報の入力を、スプレッドシートの2つのタブだけで行う（担当者は端末を使わない）。

  「SNS確認」 全店舗共通の確認待ち一覧（review.csv と同じ列＋「反映結果」）。担当者は「判定」などを記入する。
  「SNS投稿」 投稿URL・投稿日時・本文の入力（任意）。「状態（取込結果）」は処理側が書く。

店舗ごとのタブは作らない。既存のタブは削除・作り直しをせず、この2つ以外のタブには触れない。
値の書き込みはすべて valueInputOption=RAW（「=」で始まる文字列も数式として実行されない）。

client は SheetsClient（sheets.py）または MemorySheets と同じ呼び出し方のもの：
metadata / get_values / batch_update_values / batch_update。

1行目は使い方の説明、2行目が見出し、3行目からがデータ（1〜2行目は固定表示）。
"""
import re
import unicodedata
from datetime import datetime, timezone

from ..models import Condition
from . import posts as posts_mod
from .review import (RowError, ACTIONS, APPROVING, CANCEL, CONDITION_LABEL, FINAL, HEADER, HOLD, OPERATOR_COLUMNS,
                     RECHECK, SHOP_LABELS, queue_items, queue_row, queue_sort_key, recent_applied,
                     snapshot_observation, validate_rows)
from .models import Review
from .source import shop_id_for

REVIEW_SHEET = "SNS確認"
POSTS_SHEET = "SNS投稿"
RESULT_COLUMN = "反映結果"
REVIEW_HEADER = HEADER + [RESULT_COLUMN]
POSTS_HEADER = ["店舗", "画像ファイル名", "投稿URL", "投稿日時", "投稿本文", "状態（取込結果）"]
POSTS_STATUS = "状態（取込結果）"
HEADER_ROW = 2            # 見出しの行（1行目は説明）
FIRST_DATA_ROW = 3
STALE_PREFIX = "要再確認"   # 判定の後に認識結果が変わった行（担当者が見直して反映結果欄を消すまで反映しない）
CELL_LIMIT = 50000        # スプレッドシートの1セルの文字数上限

REVIEW_HOWTO = ("使い方：「判定」で 承認／商品修正／価格修正／状態修正／対象外／保留／承認取消／要再確認 を選び、"
                "「確認者」に名前を入れる。商品修正は修正商品ID、価格修正は修正価格、状態修正は修正状態も入れる。"
                "次回の処理で反映され、結果が「反映結果」に出る。反映済みの行（区分＝承認済み・対象外）は7日間残り、"
                "判定を「承認取消」にすると価格が比較対象から外れる。区分＝自動採用の行（24時間以内の価格）も"
                "承認取消／対象外／要再確認で価格を止められ、承認／修正で戻せる。反映結果が「要再確認：…」の行は内容を見直し、"
                "反映結果欄を消すと反映される。")
APPLIED_LABELS = {"approved": "承認済み", "excluded": "対象外"}
AUTO_LABEL, AUTO_CANCELLED_LABEL = "自動採用", "自動採用（取消済み）"
RESULT_WORDS = {"approved": "承認済み", "approved:product": "商品を修正して反映済み",
                "approved:price": "価格を修正して反映済み", "approved:condition": "状態を修正して反映済み",
                "excluded": "対象外として反映済み", "held": "保留中",
                "cancelled": "承認取消済み（この回の価格反映で比較対象から外した）",
                "recheck": "再確認待ち（別の担当者が判定を選び直す）"}
POSTS_HOWTO = ("使い方：画像をドライブの店舗フォルダに保存し、必要なら1画像1行で投稿URL・投稿日時（例 2026-12-19 12:40）・"
               "投稿本文を入れる。1投稿に画像が複数あれば、2行目以降は投稿日時・本文を省略できる（同じ投稿URLの行から引き継ぐ）。"
               "「状態（取込結果）」は処理側が書く。")
CONDITION_CHOICES = ["シュリンクあり", "シュリンクなし", "未開封", "テープカット"]
STORE_CHOICES = ["メゾン", "番長", "だるま長野"]
STORE_LABELS = {"maison": "メゾン", "bancho": "番長", "daruma_nagano": "だるま長野"}


# ---------------------------------------------------------------- 共通

def column_letter(index: int) -> str:
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


def _tabs(client) -> dict:
    return {s["properties"]["title"]: s["properties"] for s in client.metadata().get("sheets", [])}


def _sheet_text(value):
    """シートに書く値：数値はそのまま、文字列は制御文字を除き上限で切る（RAW で書くため数式にはならない）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return value
    text = "".join(ch for ch in str(value) if ch in "\n\t" or unicodedata.category(ch) != "Cc")
    return text[:CELL_LIMIT]


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _posted_text(value) -> str:
    """投稿日時のセル。シートが日時として解釈した値は数値（1899-12-30 起点の日数）で読まれるので、
    日本時間の「YYYY-MM-DD HH:MM」に戻す（時刻の無い日付だけの値は時刻なしのまま＝日時エラー）。"""
    from datetime import datetime, timedelta  # noqa: PLC0415
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 20000 < value < 80000:
        when = datetime(1899, 12, 30) + timedelta(days=float(value))
        if float(value).is_integer():
            return when.strftime("%Y-%m-%d")
        when = (when + timedelta(seconds=30)).replace(second=0, microsecond=0)
        return when.strftime("%Y-%m-%d %H:%M")
    return _text(value)


def _read_table(client, sheet: str, header: list) -> list[tuple[int, dict]]:
    """(シートの行番号, {見出し: 値}) の一覧（見出しは2行目から列名で探す。列の並べ替えにも追従）。"""
    last = column_letter(max(len(header) + 10, 26) - 1)
    values = client.get_values(f"'{sheet}'!A{HEADER_ROW}:{last}")
    if not values:
        return []
    names = [_text(h) for h in values[0]]
    missing = [h for h in header if h not in names]
    if missing:
        raise ValueError(f"「{sheet}」の見出し（{HEADER_ROW}行目）に {'・'.join(missing)} が無い")
    index = {h: names.index(h) for h in header}
    out = []
    for n, row in enumerate(values[1:], start=FIRST_DATA_ROW):
        if not any(_text(v) for v in row):
            continue
        out.append((n, {h: (row[i] if i < len(row) else "") for h, i in index.items()}))
    return out


def _list_rule(choices: list, strict: bool) -> dict:
    return {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": c} for c in choices]},
            "showCustomUi": True, "strict": strict}


def _validation_requests(sheet_id: int, header: list, rules: dict, start: int, end: int) -> list:
    return [{"setDataValidation": {
        "range": {"sheetId": sheet_id, "startRowIndex": start, "endRowIndex": end,
                  "startColumnIndex": header.index(col), "endColumnIndex": header.index(col) + 1},
        "rule": rule}} for col, rule in rules.items()]


def _review_rules() -> dict:
    return {"判定": _list_rule(list(ACTIONS), True), "修正状態": _list_rule(CONDITION_CHOICES, False)}


def _posts_rules() -> dict:
    return {"店舗": _list_rule(STORE_CHOICES, False)}


# ---------------------------------------------------------------- タブの用意

def refresh_review_dropdowns(client) -> None:
    """既にある「SNS確認」の「判定」列の選択肢を最新（承認取消・要再確認を含む）にする。
    列は見出しの位置で探す（列の並べ替えに追従）。入力規則だけを書き、値は変えない。"""
    props = _tabs(client).get(REVIEW_SHEET)
    if props is None:
        return
    heading = client.get_values(f"'{REVIEW_SHEET}'!A{HEADER_ROW}:{column_letter(len(REVIEW_HEADER) + 9)}{HEADER_ROW}")
    names = [_text(v) for v in (heading[0] if heading else [])]
    if "判定" not in names:
        return
    col = names.index("判定")
    rows = props.get("gridProperties", {}).get("rowCount", 1000)
    client.batch_update([{"setDataValidation": {
        "range": {"sheetId": props["sheetId"], "startRowIndex": HEADER_ROW, "endRowIndex": rows,
                  "startColumnIndex": col, "endColumnIndex": col + 1},
        "rule": _review_rules()["判定"]}}])


def ensure_tabs(client, *, rows: int = 1000) -> list[str]:
    """「SNS確認」「SNS投稿」が無ければ作る（見出し・説明・選択肢つき）。作ったタブ名を返す。

    既にあるタブは作り直さない。見出しが空なら書き、別の内容があれば止める（他人の表を上書きしない）。"""
    tabs = _tabs(client)
    created = []
    specs = ((REVIEW_SHEET, REVIEW_HEADER, REVIEW_HOWTO, _review_rules()),
             (POSTS_SHEET, POSTS_HEADER, POSTS_HOWTO, _posts_rules()))
    for name, header, howto, rules in specs:
        if name in tabs:
            current = client.get_values(f"'{name}'!A1:{column_letter(len(header) - 1)}{HEADER_ROW}")
            heading = [_text(v) for v in (current[HEADER_ROW - 1] if len(current) >= HEADER_ROW else [])]
            if not any(heading):
                if any(_text(v) for row in current for v in row):
                    raise ValueError(f"「{name}」タブに別の内容がある（見出しを書けない）")
                client.batch_update_values([{"range": f"'{name}'!A1:{column_letter(len(header) - 1)}{HEADER_ROW}",
                                             "values": [[howto] + [""] * (len(header) - 1), header]}], "RAW")
            elif any(h not in heading for h in header):
                raise ValueError(f"「{name}」タブの見出しが想定と違う（{'・'.join(h for h in header if h not in heading)} が無い）")
            continue
        client.batch_update([{"addSheet": {"properties": {
            "title": name, "gridProperties": {"rowCount": rows, "columnCount": max(26, len(header)),
                                              "frozenRowCount": HEADER_ROW}}}}])
        sheet_id = _tabs(client)[name]["sheetId"]
        client.batch_update_values([{"range": f"'{name}'!A1:{column_letter(len(header) - 1)}{HEADER_ROW}",
                                     "values": [[howto] + [""] * (len(header) - 1), header]}], "RAW")
        client.batch_update(_validation_requests(sheet_id, header, rules, HEADER_ROW, rows))
        created.append(name)
    return created


# ---------------------------------------------------------------- 投稿情報（SNS投稿）

def _post_status(meta: dict) -> str:
    if meta.get("posted_at_error"):
        return "日時エラー：" + meta["posted_at_error"]
    cond = meta.get("condition_hint") or ""
    label = CONDITION_LABEL.get(Condition(cond), cond) if cond in {c.value for c in Condition} else cond
    parts = [f"状態 {label or '不明（本文に記載なし）'}"]
    if meta.get("pop_date"):
        parts.append(f"掲載日 {meta['pop_date']}")
    if meta.get("conditions_note"):
        parts.append(f"条件 {meta['conditions_note']}")
    if meta.get("notes"):
        parts.append("注記 " + "／".join(meta["notes"]))
    return "取込済み：" + "／".join(parts)


def read_posts(client, *, game_hints: dict | None = None, write_status: bool = True) -> dict[str, dict]:
    """「SNS投稿」を読み、{shop_id: {画像ファイル名: meta}}（engine の meta と同じ形）を返す。

    日時の検証・本文からの抽出は posts.py と同じ（読めない日時は空にして posted_at_error に理由）。
    同じ投稿URLの行から投稿日時・本文を引き継ぐ。各行の結果は「状態（取込結果）」列だけに書く。"""
    rows = _read_table(client, POSTS_SHEET, POSTS_HEADER)
    status: dict[int, str] = {}
    chosen: dict[tuple, tuple] = {}       # (shop, image) → (行番号, PostMeta)
    by_url: dict[str, tuple] = {}         # 投稿URL → (投稿日時, 本文)（入力のある最初の行）
    parsed = []
    for n, r in rows:
        shop = shop_id_for(r["店舗"])
        image = _text(r["画像ファイル名"])
        url = _text(r["投稿URL"])
        if not shop:
            status[n] = f"エラー：店舗「{_text(r['店舗'])}」が分からない（{'／'.join(STORE_CHOICES)}）"
            continue
        if not image or image.startswith(".") or "/" in image or "\\" in image:
            status[n] = "エラー：画像ファイル名はファイル名だけを入れる"
            continue
        posted, text = _posted_text(r["投稿日時"]), str(r["投稿本文"] or "")
        if url and (posted or text.strip()):
            by_url.setdefault(url, (posted, text))
        parsed.append((n, shop, image, url, posted, text))
    for n, shop, image, url, posted, text in parsed:
        inherit = by_url.get(url, ("", "")) if url else ("", "")
        meta = posts_mod.PostMeta(image, url, posts_mod.post_id_from_url(url), posted or inherit[0],
                                  text if text.strip() else inherit[1])
        prev = chosen.get((shop, image))
        if prev:
            status[prev[0]] = f"重複のため不使用（{n}行目を使用）"
        chosen[(shop, image)] = (n, meta)
    out: dict[str, dict] = {}
    for (shop, image), (n, meta) in chosen.items():
        m = posts_mod._meta(meta, shop, (game_hints or {}).get(shop, ""))
        out.setdefault(shop, {})[image] = m
        status[n] = _post_status(m)
    if write_status:
        col = column_letter(POSTS_HEADER.index(POSTS_STATUS))
        current = {n: _text(r[POSTS_STATUS]) for n, r in rows}
        data = [{"range": f"'{POSTS_SHEET}'!{col}{n}", "values": [[_sheet_text(text)]]}
                for n, text in sorted(status.items()) if current.get(n) != text]
        if data:
            client.batch_update_values(data, "RAW")
    return out


# ---------------------------------------------------------------- 確認待ち（SNS確認）

def _key_fields(row: dict) -> dict:
    """記入後に認識結果が変わったかを見る項目。価格は桁区切り・空白を除いて比べる（シートが数値として返す
    「6700」と表示用の「6,700」を同じ価格とみなす。表示形式の違いだけで要再確認にしない）。"""
    out = {k: _text(row.get(k)) for k in ("商品ID", "認識価格", "状態", "価格区分")}
    out["認識価格"] = re.sub(r"[,，\s]", "", out["認識価格"])
    return out


def _applied_row(rid: str, rec: dict, o, *, master: dict, labels: dict, crop: str) -> dict:
    """反映済み（承認・修正・対象外）の行：判定したときの観測と、処理ログの判定内容で作る。"""
    row = queue_row(rid, o, master=master, labels=labels, crop=crop)
    outcome = "approved" if rec.get("action") in APPROVING else "excluded"
    fix = rec.get("fix") or {}
    cond = fix.get("condition") or ""
    row.update({"区分": APPLIED_LABELS[outcome], "判定": rec.get("action", ""),
                "修正商品ID": fix.get("product_id") or "",
                "修正価格": fix.get("price") if fix.get("price") is not None else "",
                "修正状態": CONDITION_LABEL.get(Condition(cond), cond) if cond in {c.value for c in Condition} else cond,
                "確認者": rec.get("reviewer", ""), "メモ": fix.get("memo") or "",
                RESULT_COLUMN: RESULT_WORDS[outcome]})
    return row


def _auto_is_current(o, now) -> bool:
    """自動採用の価格が現在価格の期限内（24時間以内）か。期限切れの自動採用は「SNS確認」に出さない。"""
    from .export import FUTURE_TOLERANCE, SNS_TTL, fetched_at_of  # noqa: PLC0415
    when = fetched_at_of(o)
    now = now if now.tzinfo is not None else now.astimezone()
    return when is not None and now - SNS_TTL <= when <= now + FUTURE_TOLERANCE


def queue_targets(observations, *, decided_ids=(), applied: dict | None = None, include_auto: bool = False,
                  now=None) -> list[tuple]:
    """「SNS確認」に確認待ち・自動採用として並べる (確認ID, 観測)。write_queue と切り出し画像のリンク作成で共通。
    反映済み（承認・修正・対象外）の確認IDは除く。自動採用は include_auto のときだけ、期限内のものだけ。"""
    applied = dict(applied or {})
    open_ids = {rid for rid, rec in applied.items() if rec.get("action") not in FINAL}
    decided = (set(decided_ids or ()) | (set(applied) - open_ids)) - open_ids
    now = now or datetime.now(timezone.utc)
    return [(rid, o) for rid, o in queue_items(observations, include_auto=include_auto, skip_ids=decided)
            if o.review != Review.AUTO or _auto_is_current(o, now)]


def write_queue(client, observations, *, master: dict, decided_ids: set, crop_links: dict | None = None,
                shop_labels: dict | None = None, include_auto: bool = False, applied: dict | None = None,
                now=None) -> dict:
    """確認待ちの一覧を「SNS確認」に書き直す。

    - 反映済み（decided_ids）の確認IDは確認待ちに並べない。
    - applied（review.applied_state の処理ログ）があれば、反映から7日以内の承認・修正・対象外の行を
      「区分＝承認済み／対象外」で確認待ちの後に残す（判定を「承認取消」に変えて取り消せる）。
      表示は判定したときの観測（処理ログに保存）。シートにある行は記入内容・反映結果を残す。
      最後の判定が 保留・承認取消・要再確認 の確認IDは確認待ちとして並べる（要再確認は区分も要再確認）。
    - 担当者が記入した行（記入欄のどれかが空でない）で未反映のものは、記入内容ごと残す（消さない）。
      記入後に認識結果（商品ID・価格・状態・価格区分）が変わっていれば最新の内容に直し、
      反映結果を「要再確認：…」にして、見直すまで反映しない。
    - 切り出し画像の列は crop_links（確認ID → ドライブのURL）があればそのURL、無ければファイル名。
    - include_auto なら、自動採用（24時間以内の価格）も確認待ちの後に「区分＝自動採用」で並べる
      （承認取消・対象外・要再確認で価格を止め、承認／修正で戻せる）。取り消し中は「自動採用（取消済み）」。
    - 店舗→画像→位置の順。戻り値は件数。"""
    ensure_tabs(client)
    refresh_review_dropdowns(client)
    labels = {**SHOP_LABELS, **(shop_labels or {})}
    existing = _read_table(client, REVIEW_SHEET, REVIEW_HEADER)
    applied = dict(applied or {})
    open_ids = {rid for rid, rec in applied.items() if rec.get("action") not in FINAL}
    decided = (set(decided_ids or ()) | (set(applied) - open_ids)) - open_ids
    items = queue_targets(observations, decided_ids=decided_ids, applied=applied, include_auto=include_auto,
                          now=now)
    by_id = dict(items)
    all_ids = {rid: o for rid, o in queue_items(observations, include_auto=True)}

    def crop_of(rid, o):
        return (crop_links or {}).get(rid) or (o.crop_path.rsplit("/", 1)[-1] if o.crop_path else "")

    fresh = {}
    for rid, o in items:
        fresh[rid] = queue_row(rid, o, master=master, labels=labels, crop=crop_of(rid, o))
        fresh[rid][RESULT_COLUMN] = ""
        last = applied.get(rid, {}).get("action")
        if last == RECHECK:
            fresh[rid]["区分"] = RECHECK
        elif last == CANCEL and o.review == Review.AUTO:
            fresh[rid]["区分"] = AUTO_CANCELLED_LABEL
    shown, snapshots = {}, {}
    for rid, rec in recent_applied(applied, now).items():
        o = snapshot_observation(rec) or all_ids.get(rid)
        if o is None:
            continue
        snapshots[rid] = o
        shown[rid] = _applied_row(rid, rec, o, master=master, labels=labels, crop=crop_of(rid, o))
    kept, stale = {}, 0
    for _n, r in existing:
        rid = _text(r["確認ID"])
        if rid in shown:                 # 反映済みの行：記入内容・反映結果・画像リンクはシートのまま
            old = shown[rid]
            shown[rid] = {**old, **{c: r.get(c, "") for c in OPERATOR_COLUMNS},
                          RESULT_COLUMN: r.get(RESULT_COLUMN) or old[RESULT_COLUMN],
                          "切り出し画像": r.get("切り出し画像") or old["切り出し画像"]}
            continue
        filled = any(_text(r.get(c)) for c in OPERATOR_COLUMNS)
        if not filled or (rid and rid in decided):
            continue
        row = {h: r.get(h, "") for h in REVIEW_HEADER}
        new = fresh.get(rid)
        if new is not None:
            before, after = _key_fields(row), _key_fields(new)
            refreshed = {**new, **{c: row[c] for c in OPERATOR_COLUMNS}, RESULT_COLUMN: row[RESULT_COLUMN]}
            if before != after:
                diff = "、".join(f"{k} {before[k] or '空'}→{after[k] or '空'}" for k in before if before[k] != after[k])
                refreshed[RESULT_COLUMN] = f"{STALE_PREFIX}：記入後に認識結果が変わった（{diff}）。見直して、この欄を消すと反映"
                stale += 1
            row = refreshed
        kept[rid or f"#行{_n}"] = row
    rows = dict(fresh)
    rows.update(kept)
    rows.update(shown)

    def sort_key(item):              # 確認待ち → 自動採用 → 反映済み（承認済み・対象外）
        rid, row = item
        group = 1 if rid in shown else 0
        o = snapshots.get(rid) or all_ids.get(rid) or by_id.get(rid)
        if o is not None:
            return (group, 0) + queue_sort_key(rid, o)
        return (group, 1, _text(row.get("店舗")), _text(row.get("画像")), _text(row.get("位置")), rid)

    ordered = [row for _rid, row in sorted(rows.items(), key=sort_key)]
    values = [[_sheet_text(row.get(h, "")) for h in REVIEW_HEADER] for row in ordered]
    last_col = column_letter(len(REVIEW_HEADER) - 1)
    old_last = max((n for n, _ in existing), default=FIRST_DATA_ROW - 1)
    blank_rows = max(0, old_last - (FIRST_DATA_ROW - 1) - len(values))
    values += [[""] * len(REVIEW_HEADER) for _ in range(blank_rows)]
    _ensure_rows(client, REVIEW_SHEET, FIRST_DATA_ROW - 1 + len(values), REVIEW_HEADER, _review_rules())
    data = [{"range": f"'{REVIEW_SHEET}'!A1:{last_col}{HEADER_ROW}",
             "values": [[REVIEW_HOWTO] + [""] * (len(REVIEW_HEADER) - 1), list(REVIEW_HEADER)]}]
    if values:
        data.append({"range": f"'{REVIEW_SHEET}'!A{FIRST_DATA_ROW}:{last_col}{FIRST_DATA_ROW - 1 + len(values)}",
                     "values": values})
    client.batch_update_values(data, "RAW")
    return {"rows": len(ordered), "new": len([r for r in fresh if r not in kept]), "kept": len(kept),
            "stale": stale, "applied": len(shown)}


def _ensure_rows(client, sheet: str, needed: int, header: list, rules: dict) -> None:
    props = _tabs(client)[sheet]
    have = props.get("gridProperties", {}).get("rowCount", 0)
    if needed <= have:
        return
    extra = needed - have + 200
    client.batch_update([{"appendDimension": {"sheetId": props["sheetId"], "dimension": "ROWS", "length": extra}}]
                        + _validation_requests(props["sheetId"], header, rules, have, have + extra))


def read_decisions(client, *, master_ids: set, known_ids: set | None,
                   observations_by_id: dict | None = None, master: dict | None = None,
                   applied: dict | None = None) -> tuple[list, list]:
    """「SNS確認」の記入済みの行を review.load_decisions と同じ検証で Decision にする。
    行番号はシートの行。反映結果が「要再確認：…」の行は担当者が見直すまで読まない。
    observations_by_id があれば、行に表示されている 商品ID・認識価格・状態・価格区分 が現在の認識結果と
    同じ行だけを反映する（表示と違う内容のまま承認しない）。反映済みの行は判定したときの観測と比べる。
    承認取消は表示内容に関係なく受け付ける（取り消しは常に安全側）。

    applied（review.applied_state の処理ログ）があれば、処理ログにある確認IDも有効とし、
    前回と同じ判定の行（反映済みのまま・保留のまま）は読まない（毎回の反映・保存を省く）。"""
    final = {rid: rec for rid, rec in (applied or {}).items() if rec.get("action") in FINAL}
    rows = [(n, r) for n, r in _read_table(client, REVIEW_SHEET, REVIEW_HEADER)
            if not _text(r.get(RESULT_COLUMN)).startswith(STALE_PREFIX)]
    mismatched = []
    if observations_by_id is not None:
        keep = []
        for n, r in rows:
            rid = _text(r.get("確認ID"))
            o = snapshot_observation(final.get(rid)) or observations_by_id.get(rid)
            if _text(r.get("判定")) == CANCEL:
                o = None
            if o is not None and any(_text(v) for k, v in r.items() if k in OPERATOR_COLUMNS):
                shown = _key_fields(r)
                now = _key_fields(queue_row(_text(r.get("確認ID")), o, master=master or {}, labels=SHOP_LABELS))
                if shown != now:
                    mismatched.append(RowError.make(n, _text(r.get("確認ID")),
                                                    f"{STALE_PREFIX}：表示と現在の認識結果が違う（見直して反映結果欄を消す）"))
                    continue
            keep.append((n, r))
        rows = keep
    if known_ids is not None and applied:
        known_ids = set(known_ids) | {rid for rid, rec in applied.items() if rec.get("observation")}
    decisions, errors = validate_rows(rows, master_ids=master_ids, known_ids=known_ids)
    if applied is not None:
        shown = {_text(r.get("確認ID")): _text(r.get(RESULT_COLUMN)) for _n, r in rows}
        changed = []
        for d in decisions:
            prev = applied.get(d.review_id)
            if prev and prev.get("digest") == d.digest:
                continue
            if not prev and d.action in (HOLD, RECHECK) and \
                    shown.get(d.review_id) == RESULT_WORDS["recheck" if d.action == RECHECK else "held"]:
                continue
            changed.append(d)
        decisions = changed
    return decisions, list(errors) + mismatched


def outcomes(summary: dict, errors=()) -> dict:
    """apply_decisions の結果と検証の誤りから、確認ID（または行番号）→ 反映結果の文言。"""
    words = RESULT_WORDS
    out = {}
    for rid, result in (summary or {}).get("results", {}).items():
        out[rid] = ("誤り：" + result[len("error:"):]) if result.startswith("error:") else words.get(result, result)
    for err in errors:
        key = getattr(err, "review_id", "") or getattr(err, "line", 0)
        if key:
            message = getattr(err, "message", "") or str(err)
            out[key] = message if message.startswith(STALE_PREFIX) else "誤り：" + message
    return out


def mark_applied(client, results: dict) -> int:
    """反映結果の列に結果（承認済み／誤り：理由 など）を書く。results は 確認ID または行番号 → 文言。
    その列のセルだけを書き、書いた件数を返す。"""
    if not results:
        return 0
    rows = _read_table(client, REVIEW_SHEET, REVIEW_HEADER)
    col = column_letter(REVIEW_HEADER.index(RESULT_COLUMN))
    data = []
    for n, r in rows:
        text = results.get(_text(r["確認ID"])) if _text(r["確認ID"]) else None
        if text is None:
            text = results.get(n)
        if text is not None and _text(r.get(RESULT_COLUMN)) != text:
            data.append({"range": f"'{REVIEW_SHEET}'!{col}{n}", "values": [[_sheet_text(text)]]})
    if data:
        client.batch_update_values(data, "RAW")
    return len(data)
