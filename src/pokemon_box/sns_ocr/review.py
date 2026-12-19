"""確認・承認機能（ローカルの最小構成）。

確認待ちの観測を review.csv（Excel・Numbers・Google スプレッドシートで編集できる）と、
切り出し画像を並べた静的な review.html に書き出す。担当者が review.csv の「判定」列などを
記入したら `apply` で取り込み、承認済みの観測を承認済みファイル（JSON lines）に追記し、
商品の識別結果（参照画像・別名・対象外）だけを認識辞書に登録する。

- 承認した**価格**はその POP（その観測）だけのもの。過去に承認した価格を新しい観測に
  使い回すことはしない（再利用するのは辞書に入る商品の識別だけ）。
- 同じ CSV を何度取り込んでも、承認済みの記録・辞書の登録は重複しない
  （確認ID＋判定内容のハッシュを処理済みログに記録）。判定を変えた場合は、前回の辞書登録を
  取り消してから新しい判定を反映する。

使い方:
  python -m pokemon_box.sns_ocr.review export --data <data_dir> --run latest --out <dir> --master <master.csv>
  python -m pokemon_box.sns_ocr.review apply --data <data_dir> --csv <dir>/review.csv --master <master.csv>
"""
import argparse
import csv
import copy
import hashlib
import html
import json
import re
import shutil
import sys
from dataclasses import dataclass, fields
from datetime import datetime
from pathlib import Path

from ..models import Condition
from .models import Availability, PriceKind, Review, SnsObservation

# ---------------------------------------------------------------- 列・語彙

COLUMNS = ["確認ID", "区分", "店舗", "画像", "位置", "切り出し画像", "認識した商品名", "商品ID",
           "商品名（マスタ）", "候補（マスタ）", "状態", "認識価格", "価格区分", "買取条件", "投稿日時",
           "POP日付", "確認が必要な理由"]
OPERATOR_COLUMNS = ["判定", "修正商品ID", "修正価格", "修正状態", "確認者", "メモ"]
HEADER = COLUMNS + OPERATOR_COLUMNS

APPROVE, FIX_PRODUCT, FIX_PRICE, FIX_CONDITION, EXCLUDE, HOLD, CANCEL, RECHECK = (
    "承認", "商品修正", "価格修正", "状態修正", "対象外", "保留", "承認取消", "要再確認")
ACTIONS = (APPROVE, FIX_PRODUCT, FIX_PRICE, FIX_CONDITION, EXCLUDE, HOLD, CANCEL, RECHECK)
APPROVING = (APPROVE, FIX_PRODUCT, FIX_PRICE, FIX_CONDITION)
FINAL = APPROVING + (EXCLUDE,)       # 反映済み（確認待ちに戻さない）判定。保留・承認取消・要再確認は確認待ちのまま
APPLIED_RETENTION_DAYS = 7          # 反映済みの行を「SNS確認」に残す日数（この間は承認取消ができる）
# 自動採用の行で価格を止める判定（承認済みファイルに確認IDごとの記録を残し、export.load_approved が
# 同じ確認ID＝同じ画像（sha）・位置の自動採用を使わない。同じ画像を読み直しても復活しない）
AUTO_OVERRIDES = (CANCEL, RECHECK, EXCLUDE)

PRICE_MIN, PRICE_MAX = 100, 10_000_000

CONDITION_INPUT = {
    "sealed": Condition.SEALED, "シュリンクあり": Condition.SEALED,
    "unsealed": Condition.UNSEALED, "シュリンクなし": Condition.UNSEALED,
    "unopened": Condition.UNOPENED, "未開封": Condition.UNOPENED,
    "tape_cut": Condition.TAPE_CUT, "テープカット": Condition.TAPE_CUT,
    "unknown": Condition.UNKNOWN,
}
CONDITION_LABEL = {Condition.SEALED: "シュリンクあり", Condition.UNSEALED: "シュリンクなし",
                   Condition.UNOPENED: "未開封", Condition.TAPE_CUT: "テープカット",
                   Condition.OPENED: "開封済み", Condition.UNKNOWN: "unknown（不明）"}
PRICE_KIND_LABEL = {PriceKind.NORMAL: "通常", PriceKind.STORE_ONLY: "店頭限定",
                    PriceKind.PICKUP: "PickUp", PriceKind.CARTON: "カートン"}
AVAILABILITY_LABEL = {Availability.NO_PRICE: "価格の掲載なし", Availability.STOPPED: "買取停止の記号",
                      Availability.UNDETERMINED: "読めない"}
SHOP_LABELS = {"daruma_nagano": "だるま買取 長野店", "bancho": "買取番長", "maison": "トレカメゾン"}

# 商品名で識別する店舗（承認時は参照画像ではなく別名・OCR修正を辞書に入れる）
NAME_IDENTIFIED_SHOPS = {"maison"}


# ---------------------------------------------------------------- 観測の読み書き

_ENUMS = {"condition": Condition, "price_kind": PriceKind, "availability": Availability, "review": Review}
_FIELD_NAMES = {f.name for f in fields(SnsObservation)}


def observation_from_dict(d: dict) -> SnsObservation:
    data = {k: v for k, v in d.items() if k in _FIELD_NAMES}
    for k, enum in _ENUMS.items():
        if k in data and data[k] not in (None, ""):
            data[k] = enum(str(data[k]))
        else:
            data.pop(k, None)
    reasons = data.get("review_reasons")
    if isinstance(reasons, str):
        data["review_reasons"] = [r for r in reasons.split("／") if r]
    elif reasons is None:
        data["review_reasons"] = []
    for k in ("row", "col"):
        if k in data:
            data[k] = int(data[k] or 0)
    if "price" in data:
        data["price"] = None if data["price"] in (None, "") else int(data["price"])
    if "confidence" in data:
        data["confidence"] = float(data["confidence"] or 0)
    return SnsObservation(**data)


def load_observations(path) -> list[SnsObservation]:
    """observations.json（dataclasses.asdict の一覧。列挙型は文字列）を読む。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("observations", [])
    return [observation_from_dict(d) for d in raw]


def _obs_json(o: SnsObservation) -> dict:
    row = o.as_row()
    row["review_reasons"] = list(o.review_reasons)
    return row


# ---------------------------------------------------------------- 書き出し

def review_id(o: SnsObservation) -> str:
    return "|".join([o.shop_id, o.image_id, o.slot, str(o.price_kind), str(o.condition)])


def assign_ids(observations) -> dict[str, SnsObservation]:
    """確認ID → 観測。同じ ID が複数あれば 2 件目以降に「#2」…を付ける（並び順に依存しない
    よう、衝突時は観測の内容でソートしてから番号を振る）。"""
    groups: dict[str, list] = {}
    for o in observations:
        groups.setdefault(review_id(o), []).append(o)
    out = {}
    for rid, group in groups.items():
        group = sorted(group, key=lambda o: (o.conditions_note, o.raw_name, o.price_text, str(o.price)))
        for i, o in enumerate(group):
            out[rid if i == 0 else f"{rid}#{i + 1}"] = o
    return out


def _price_cell(o: SnsObservation) -> str:
    if o.price is not None:
        return f"{o.price:,}"
    label = AVAILABILITY_LABEL.get(o.availability, "")
    return f"（{label}{'：' + o.price_text if o.price_text else ''}）" if label else o.price_text


def _candidates_cell(text: str, master: dict) -> str:
    parts = []
    for item in (text or "").split("|"):
        if not item:
            continue
        pid, _, score = item.partition(":")
        name = master.get(pid, "（マスタに無い）")
        parts.append(f"{pid} {name}" + (f"（{score}）" if score else ""))
    return " ／ ".join(parts)


def _safe_name(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", text).strip("_") or "crop"


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value):
    """表計算ソフトで開いたときに数式として実行されないよう、= + - @ で始まる文字列の先頭に ' を付ける。"""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def queue_items(observations, *, include_auto: bool = False, skip_ids=None) -> list[tuple]:
    """確認に並べる (確認ID, 観測) を、確認待ち→店舗→画像→位置の順で返す（CSV・シート共通）。"""
    wanted = (Review.PENDING, Review.AUTO) if include_auto else (Review.PENDING,)
    ids = assign_ids(observations)
    order = sorted(ids.items(), key=lambda kv: queue_sort_key(kv[0], kv[1]))
    return [(rid, o) for rid, o in order if o.review in wanted and rid not in (skip_ids or ())]


def queue_sort_key(rid: str, o: SnsObservation) -> tuple:
    return (o.review != Review.PENDING, o.shop_id, o.image_name, o.row, o.col, rid)


def queue_row(rid: str, o: SnsObservation, *, master: dict, labels: dict, crop: str = "") -> dict:
    """確認の1行（列は HEADER。担当者の記入欄は空）。CSV とシートで同じ行を使う。"""
    return {
        "確認ID": rid,
        "区分": "確認待ち" if o.review == Review.PENDING else "自動採用",
        "店舗": labels.get(o.shop_id, o.shop_id),
        "画像": o.image_name,
        "位置": o.slot,
        "切り出し画像": crop,
        "認識した商品名": o.raw_name,
        "商品ID": o.product_id,
        "商品名（マスタ）": master.get(o.product_id, o.product_name) if o.product_id else "",
        "候補（マスタ）": _candidates_cell(o.candidates, master),
        "状態": CONDITION_LABEL.get(o.condition, str(o.condition)),
        "認識価格": _price_cell(o),
        "価格区分": PRICE_KIND_LABEL.get(o.price_kind, str(o.price_kind)),
        "買取条件": o.conditions_note,
        "投稿日時": o.posted_at,
        "POP日付": o.pop_date,
        "確認が必要な理由": "／".join(o.review_reasons),
        **{c: "" for c in OPERATOR_COLUMNS},
    }


def export_queue(observations, *, data_dir: Path, out_dir: Path, master: dict,
                 shop_labels: dict | None = None, include_auto: bool = False,
                 meta: dict | None = None, skip_ids: set | None = None) -> tuple[Path, Path]:
    """確認待ち（include_auto なら自動採用も「区分=自動採用」で）を review.csv / review.html に書く。"""
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    labels = {**SHOP_LABELS, **(shop_labels or {})}
    out_dir.mkdir(parents=True, exist_ok=True)
    crops_dir = out_dir / "crops"
    rows = []
    for rid, o in queue_items(observations, include_auto=include_auto, skip_ids=skip_ids):
        crop_rel = ""
        if o.crop_path:
            src = data_dir / o.crop_path
            if src.is_file():
                crops_dir.mkdir(exist_ok=True)
                dst = crops_dir / f"{_safe_name(rid)}{src.suffix or '.png'}"
                shutil.copy2(src, dst)
                crop_rel = dst.relative_to(out_dir).as_posix()
        rows.append(queue_row(rid, o, master=master, labels=labels, crop=crop_rel))
    csv_path = out_dir / "review.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HEADER)
        w.writeheader()
        w.writerows({k: csv_safe(v) for k, v in r.items()} for r in rows)
    html_path = out_dir / "review.html"
    html_path.write_text(_render_html(rows), encoding="utf-8")
    (out_dir / "review_meta.json").write_text(json.dumps(
        {**(meta or {}), "exported_at": datetime.now().isoformat(timespec="seconds"), "rows": len(rows)},
        ensure_ascii=False, indent=1), encoding="utf-8")
    return csv_path, html_path


_HOWTO = """<h1>SNS POP 確認・承認</h1>
<ol>
<li>この画面で切り出し画像と認識結果を見比べる（この画面は読み取り専用）。</li>
<li>同じフォルダの <b>review.csv</b> を Excel・Numbers・Google スプレッドシートで開き、
「判定」に 承認／商品修正／価格修正／状態修正／対象外／保留／承認取消／要再確認 のいずれかを入れ、
「確認者」に名前を入れる（空欄の行は未確認のまま残る）。</li>
<li>商品修正は「修正商品ID」、価格修正は「修正価格」、状態修正は「修正状態」
（シュリンクあり／シュリンクなし／未開封／テープカット）も入れる。</li>
<li>CSV 形式のまま保存し、<code>python -m pokemon_box.sns_ocr.review apply --data &lt;データフォルダ&gt;
--csv &lt;このフォルダ&gt;/review.csv --master &lt;商品マスタ&gt;</code> を実行する。</li>
<li>承認した価格はこの POP だけに使われる。商品の識別結果は次回以降の認識に再利用される。</li>
</ol>"""


def _render_html(rows: list[dict]) -> str:
    e = html.escape
    head = "".join(f"<th>{e(c)}</th>" for c in ["画像（切り出し）"] + COLUMNS)
    body = []
    for r in rows:
        img = (f'<a href="{e(r["切り出し画像"])}"><img src="{e(r["切り出し画像"])}" alt="{e(r["確認ID"])}"></a>'
               if r["切り出し画像"] else "（画像なし）")
        cls = "auto" if r["区分"] == "自動採用" else "pending"
        body.append(f'<tr class="{cls}"><td>{img}</td>' + "".join(f"<td>{e(str(r[c]))}</td>" for c in COLUMNS)
                    + "</tr>")
    return ("<!DOCTYPE html>\n<html lang=\"ja\"><head><meta charset=\"utf-8\"><title>SNS POP 確認・承認</title>"
            "<style>body{font-family:sans-serif;font-size:13px}table{border-collapse:collapse}"
            "td,th{border:1px solid #ccc;padding:3px;vertical-align:top}th{background:#eee;position:sticky;top:0}"
            "img{max-width:220px;max-height:220px}tr.auto{background:#f2fff2}</style></head><body>"
            + _HOWTO + f"<p>{len(rows)} 件</p><table><thead><tr>{head}</tr></thead><tbody>"
            + "\n".join(body) + "</tbody></table></body></html>\n")


# ---------------------------------------------------------------- 取り込み・検証

@dataclass
class Decision:
    review_id: str
    action: str
    reviewer: str
    product_id: str = ""
    price: int | None = None
    condition: Condition | None = None
    memo: str = ""
    line: int = 0

    @property
    def digest(self) -> str:
        """判定内容のハッシュ（確認者・メモは含めない：同じ判定の再取り込みは重複させない）。"""
        key = json.dumps([self.review_id, self.action, self.product_id, self.price,
                          str(self.condition) if self.condition else ""], ensure_ascii=False)
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def parse_price(text: str) -> int | None:
    t = re.sub(r"[,，、¥￥円\s]", "", text or "")
    t = t.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if not t.isdigit():
        return None
    v = int(t)
    return v if PRICE_MIN <= v <= PRICE_MAX else None


def _read_csv(path: Path) -> list[dict]:
    data = Path(path).read_bytes()
    for enc in ("utf-8-sig", "cp932"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError(f"{path}: 文字コードを判別できない（UTF-8 または Shift_JIS で保存してください）")
    return list(csv.DictReader(text.splitlines()))


class RowError(str):
    """検証の誤り（文字列としては従来どおり「N行目（確認ID）: 理由」）。行番号と確認IDも持つ。"""
    line: int = 0
    review_id: str = ""
    message: str = ""

    @classmethod
    def make(cls, line: int, review_id: str, message: str) -> "RowError":
        err = cls(f"{line}行目（{review_id or '確認IDなし'}）: {message}")
        err.line, err.review_id, err.message = line, review_id, message
        return err


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def validate_rows(rows, *, master_ids: set, known_ids: set | None = None) -> tuple[list, list]:
    """(行番号, {列名: 値}) の並びを検証して Decision にする（CSV・シート共通）。
    判定が空の行は読み飛ばす。誤りのある行は適用しない（errors に RowError）。"""
    decisions, errors = [], []
    seen = set()
    for i, r in rows:
        get = lambda k: _cell_text(r.get(k))  # noqa: E731
        action = get("判定")
        if not action:
            continue
        rid = get("確認ID")
        errs = []
        if action not in ACTIONS:
            errs.append(f"判定「{action}」は使えない（{'／'.join(ACTIONS)}）")
        if not rid:
            errs.append("確認IDが空")
        elif known_ids is not None and rid not in known_ids:
            errs.append("確認IDが今回の処理結果に無い")
        elif rid in seen:
            errs.append("同じ確認IDが複数行ある")
        if not get("確認者"):
            errs.append("確認者が空")
        pid = get("修正商品ID")
        if pid and pid not in master_ids:
            errs.append(f"修正商品ID「{pid}」は商品マスタに無い")
        elif action == FIX_PRODUCT and not pid:
            errs.append("商品修正には修正商品IDが必要")
        price = None
        if get("修正価格"):
            price = parse_price(get("修正価格"))
            if price is None:
                errs.append(f"修正価格「{get('修正価格')}」は {PRICE_MIN:,}〜{PRICE_MAX:,} の整数で入力")
        elif action == FIX_PRICE:
            errs.append("価格修正には修正価格が必要")
        cond = None
        if get("修正状態"):
            cond = CONDITION_INPUT.get(get("修正状態")) or CONDITION_INPUT.get(get("修正状態").lower())
            if cond is None:
                errs.append(f"修正状態「{get('修正状態')}」は使えない（シュリンクあり／シュリンクなし／未開封／"
                            "テープカット／sealed／unsealed／unopened／tape_cut／unknown）")
        elif action == FIX_CONDITION:
            errs.append("状態修正には修正状態が必要")
        if rid:
            seen.add(rid)
        if errs:
            errors.append(RowError.make(i, rid, "、".join(errs)))
            continue
        decisions.append(Decision(rid, action, get("確認者"), pid, price, cond, get("メモ"), i))
    return decisions, errors


def load_decisions(csv_path, *, master_ids: set, known_ids: set | None = None) -> tuple[list, list]:
    """記入済みの行を検証して Decision にする。誤りのある行は適用しない（errors に理由）。"""
    rows = enumerate(_read_csv(Path(csv_path)), start=2)
    return validate_rows(rows, master_ids=master_ids, known_ids=known_ids)


# ---------------------------------------------------------------- 反映

def _compute_reference(crop_file: Path):
    """(切り出し画像, 特徴量) を返す。OpenCV が無い・読めないときは None（参照画像は登録しない）。"""
    try:
        import cv2  # noqa: PLC0415 - 任意の依存

        from . import imaging  # noqa: PLC0415
    except ImportError:
        return None
    img = cv2.imread(str(crop_file), cv2.IMREAD_COLOR)
    if img is None:
        return None
    return img, imaging.descriptor(img)


def _read_log(path: Path) -> dict:
    """確認ID → 最後に反映した判定の記録。"""
    state = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                state[rec["review_id"]] = rec
    return state


def applied_state(log_path) -> dict:
    """承認済みの処理ログ（approved.log）の 確認ID → 最後に反映した判定の記録。"""
    return _read_log(Path(log_path))


def decided_ids(log_path) -> set:
    """反映済み（承認・修正・対象外）で確認待ちに並べない確認ID。保留・承認取消・要再確認は含めない。"""
    return {rid for rid, v in applied_state(log_path).items() if v.get("action") in FINAL}


def _parse_when(text: str, ref: datetime) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    if (when.tzinfo is None) != (ref.tzinfo is None):
        when = when.astimezone() if when.tzinfo is None else when.astimezone().replace(tzinfo=None)
    return when


def recent_applied(state: dict, now: datetime | None = None, days: int = APPLIED_RETENTION_DAYS) -> dict:
    """反映済み（FINAL）で、反映から days 日以内の記録（「SNS確認」に残して承認取消を受け付ける）。"""
    from datetime import timedelta  # noqa: PLC0415
    now = now or datetime.now().astimezone()
    out = {}
    for rid, rec in (state or {}).items():
        if rec.get("action") not in FINAL:
            continue
        when = _parse_when(rec.get("applied_at", ""), now)
        if when is not None and now - when <= timedelta(days=days):
            out[rid] = rec
    return out


def snapshot_observation(rec: dict | None) -> SnsObservation | None:
    """処理ログに残した、判定したときの観測（無ければ None）。"""
    if rec and isinstance(rec.get("observation"), dict):
        return observation_from_dict(rec["observation"])
    return None


def _append_jsonl(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _approved_file(approved_path: Path, shop_id: str) -> Path:
    """approved_path が .jsonl ならそのファイル、そうでなければ <フォルダ>/<shop_id>.jsonl。"""
    approved_path = Path(approved_path)
    return approved_path if approved_path.suffix == ".jsonl" else approved_path / f"{shop_id}.jsonl"


def build_approved(o: SnsObservation, d: Decision, master: dict | None = None) -> tuple:
    """(承認済みの観測, 承認できない理由)。元の観測は変更しない。"""
    a = copy.deepcopy(o)
    if d.product_id:
        a.product_id = d.product_id
        a.product_name = (master or {}).get(d.product_id, "")
        a.match_method = "review"
    elif a.product_id and not a.product_name:
        a.product_name = (master or {}).get(a.product_id, "")
    if d.price is not None:
        a.price = d.price
        a.availability = Availability.AVAILABLE
    if d.condition is not None:
        a.condition = d.condition
        a.raw_condition = (a.raw_condition + "／" if a.raw_condition else "") + "確認画面で修正"
    problems = []
    if not a.product_id:
        problems.append("商品IDが無い（商品修正で修正商品IDを入れる）")
    if a.condition == Condition.UNKNOWN:
        problems.append("商品状態が unknown（状態修正で状態を入れる。価格から推測しない）")
    if a.price is None and a.availability not in (Availability.STOPPED, Availability.NO_PRICE):
        problems.append("価格が無い（価格修正で修正価格を入れる）")
    if a.availability == Availability.AVAILABLE and a.price is None:
        problems.append("価格が無い")
    if problems:
        return None, "承認できない理由：" + "、".join(problems)
    a.review = Review.AUTO
    a.review_reasons = list(o.review_reasons) + [f"承認（確認者 {d.reviewer}）"]
    return a, ""


def apply_decisions(decisions, observations_by_id: dict, *, dictionary, approved_path: Path,
                    master: dict | None = None, data_dir: Path | None = None, now: str | None = None) -> dict:
    """判定を反映する。戻り値は件数と誤りの一覧。

    - 承認／商品修正／価格修正／状態修正：承認済みの観測を approved_path に追記し、商品の識別を
      辞書に登録（参照画像または別名・OCR修正）。
    - 対象外：辞書に対象外として登録（価格は出力しない）。 保留・要再確認：何もしない（確認待ちのまま）。
    - 承認取消：前回の承認（または対象外）を撤回する。承認済みファイルに withdrawn を追記し
      （export.load_approved が落とす＝次回の価格反映で比較対象から外れる）、その承認で辞書に入れた
      登録（参照画像・略称・対象外）も取り消す。取り消した後に改めて承認できる。
    - 同じ判定の再取り込みは何もしない。判定が変わった行は、前回の辞書登録を取り消してから反映。
    - 反映済みの判定を変えるときは、判定したときの観測（処理ログに保存）に対して反映する
      （画面に表示されている内容と同じ。最新の処理結果に観測が無くても取り消せる）。
    - 自動採用の行（review=AUTO）にも 承認取消・要再確認・対象外 を付けられる。承認済みファイルに
      その確認IDの停止の記録（withdrawn・auto_override）を追記し、export.load_approved は同じ確認IDの
      自動採用を使わない（同じ画像の再処理では復活しない。新しい画像は別の確認IDなので使われる）。
      改めて 承認／修正 すると、その承認が有効になる。自動採用の行は辞書に登録していないので、
      取消で辞書は変わらない（対象外は、その判定で入れた対象外の登録だけが辞書に入る）。"""
    approved_path = Path(approved_path)
    log_path = approved_path.with_suffix(".log")
    state = _read_log(log_path)
    now = now or datetime.now().isoformat(timespec="seconds")
    summary = {"approved": 0, "excluded": 0, "held": 0, "skipped": 0, "revoked": 0, "cancelled": 0,
               "recheck": 0, "references": 0, "aliases": 0, "errors": [], "results": {}}
    dict_changed = False
    for d in decisions:
        prev = state.get(d.review_id)
        o = observations_by_id.get(d.review_id)
        snap = snapshot_observation(prev)
        if snap is not None and (o is None or prev.get("action") in FINAL):
            o = snap                      # 反映済みの行は、判定したときの観測に対して判定を変える
        if o is None:
            _fail(summary, d.review_id, "確認IDが処理結果に無い")
            continue
        if prev and prev["digest"] == d.digest:
            summary["skipped"] += 1
            summary["results"][d.review_id] = _OUTCOME.get(prev["action"], "held")
            continue
        is_auto = o.review == Review.AUTO
        if d.action in (HOLD, RECHECK) and not prev and not (is_auto and d.action == RECHECK):
            key = "recheck" if d.action == RECHECK else "held"
            summary[key] += 1
            summary["results"][d.review_id] = key
            continue
        if d.action == CANCEL and not (prev and prev["action"] in FINAL) and not is_auto:
            _fail(summary, d.review_id, "取り消す承認（または対象外）が無い")
            continue
        approved = None
        if d.action in APPROVING and o.review == Review.REJECTED:
            _fail(summary, d.review_id, f"不採用の観測（{'／'.join(o.review_reasons)}）は承認できない")
            continue
        if d.action in APPROVING:
            approved, why = build_approved(o, d, master)
            if approved is None:
                _fail(summary, d.review_id, why)
                continue
        # 判定の変更：前回の辞書登録を取り消し、前回の承認は撤回を記録する
        if prev:
            reason = (f"承認取消（{prev['action']}を取消）" if d.action == CANCEL
                      else f"判定の変更（{prev['action']}→{d.action}）") + (f"：{d.memo}" if d.memo else "")
            for eid in prev.get("entry_ids", []):
                dictionary.revoke(eid, reviewer=d.reviewer, reason=reason)
                summary["revoked"] += 1
                dict_changed = True
            if prev["action"] in APPROVING:
                _append_jsonl(_approved_file(approved_path, o.shop_id),
                              {"review_id": d.review_id, "withdrawn": True, "withdrawn_by": d.reviewer,
                               "withdrawn_at": now, "reason": reason})
        if is_auto and d.action in AUTO_OVERRIDES and not (prev and prev["action"] in APPROVING):
            # 自動採用の価格を止める（前回の承認の撤回を書いた場合は、それで止まっている）
            _append_jsonl(_approved_file(approved_path, o.shop_id),
                          {"review_id": d.review_id, "withdrawn": True, "auto_override": d.action,
                           "withdrawn_by": d.reviewer, "withdrawn_at": now,
                           "reason": f"自動採用の{d.action}" + (f"：{d.memo}" if d.memo else "")})
        entry_ids = []
        if approved is not None:
            entry_ids += _feed_dictionary(o, approved, d, dictionary, data_dir, summary, master)
            rec = _obs_json(approved)
            rec.update(review_id=d.review_id, decision=d.action, approved_by=d.reviewer, approved_at=now,
                       review_memo=d.memo, dictionary_version_at_approval=str(getattr(dictionary, "version", "")))
            _append_jsonl(_approved_file(approved_path, o.shop_id), rec)
            summary["approved"] += 1
        elif d.action == EXCLUDE:
            label = o.raw_name or o.product_name
            if label:
                entry_ids.append(_fresh_entry(dictionary, dictionary.add_excluded, o.image_id, shop_id=o.shop_id,
                                              label=label, reason=d.memo or "対象外", reviewer=d.reviewer))
            summary["excluded"] += 1
        elif d.action == CANCEL:
            summary["cancelled"] += 1
        else:
            summary["recheck" if d.action == RECHECK else "held"] += 1
        dict_changed = dict_changed or bool(entry_ids)
        summary["results"][d.review_id] = _OUTCOME.get(d.action, "held")
        rec = {"review_id": d.review_id, "digest": d.digest, "action": d.action, "reviewer": d.reviewer,
               "entry_ids": entry_ids, "applied_at": now, "shop_id": o.shop_id,
               "fix": {"product_id": d.product_id, "price": d.price,
                       "condition": str(d.condition) if d.condition else "", "memo": d.memo},
               "observation": _obs_json(o)}
        _append_jsonl(log_path, rec)
        state[d.review_id] = rec
    if dict_changed:
        dictionary.save()
    summary["dictionary_version"] = str(getattr(dictionary, "version", ""))
    return summary


_OUTCOME = {APPROVE: "approved", FIX_PRODUCT: "approved:product", FIX_PRICE: "approved:price",
            FIX_CONDITION: "approved:condition",
            EXCLUDE: "excluded", HOLD: "held", CANCEL: "cancelled", RECHECK: "recheck"}


def _fail(summary: dict, rid: str, message: str) -> None:
    summary["errors"].append(f"{rid}: {message}")
    summary["results"][rid] = "error:" + message


def alias_conflict(label: str, product_id: str, master: dict | None) -> str:
    """確認画面からの略称登録を止める理由（無ければ ""）。他の商品の正式名と同じ・より近い表記、
    短すぎる表記は、1回の承認で辞書に入れない（自動の紐付けが他商品を奪わないように）。"""
    import difflib  # noqa: PLC0415
    from .matching import label_key  # noqa: PLC0415
    key = label_key(label)
    if len(key) < 4:
        return "表記が短すぎる"
    target = label_key((master or {}).get(product_id, ""))
    near = difflib.SequenceMatcher(None, key, target).ratio() if target else 0.0
    for pid, name in (master or {}).items():
        if pid == product_id:
            continue
        other = label_key(name)
        if other == key:
            return f"他の商品（{pid}）の正式名と同じ"
        if other and difflib.SequenceMatcher(None, key, other).ratio() >= max(near, 0.6):
            return f"他の商品（{pid}）の名前に同じかそれ以上近い"
    return ""


def _fresh_entry(dictionary, add, source: str, **kw) -> str:
    """辞書に登録して ID を返す。同じ内容が取り消し済みで残っていると辞書は既存（取り消し済み）の ID を
    返すので、承認取消・判定変更の後の再承認では出典に「#再登録N」を付けて新しい登録にする。"""
    is_revoked = getattr(dictionary, "is_revoked", None)
    eid = add(source=source, **kw)
    n = 1
    while is_revoked is not None and is_revoked(eid):
        n += 1
        eid = add(source=f"{source}#再登録{n}", **kw)
    return eid


def _feed_dictionary(o: SnsObservation, a: SnsObservation, d: Decision, dictionary, data_dir, summary,
                     master: dict | None = None) -> list:
    """承認した商品の識別を辞書へ。価格は辞書に入れない。"""
    ids = []
    if o.shop_id in NAME_IDENTIFIED_SHOPS or o.match_method in ("name", "alias"):
        label = o.raw_name.strip()
        conflict = alias_conflict(label, a.product_id, master) if label and master else ""
        if conflict:
            summary.setdefault("aliases_skipped", []).append(f"{d.review_id}: 略称「{label}」は登録しない（{conflict}）")
            return ids
        if label:
            official = a.product_name
            kind = "alias" if official and label == official else "ocr_correction"
            ids.append(_fresh_entry(dictionary, dictionary.add_alias, o.image_id, shop_id=o.shop_id, label=label,
                                    product_id=a.product_id, kind=kind, evidence="確認画面で承認",
                                    reviewer=d.reviewer))
            summary["aliases"] += 1
        return ids
    if o.crop_path and data_dir is not None:
        crop_file = Path(data_dir) / o.crop_path
        ref = _compute_reference(crop_file) if crop_file.is_file() else None
        if ref is not None:
            crop, vector = ref
            ids.append(_fresh_entry(dictionary, dictionary.add_reference, f"{o.image_id}:{o.slot}",
                                    shop_id=o.shop_id, product_id=a.product_id, crop=crop, vector=vector,
                                    evidence="確認画面で承認", reviewer=d.reviewer,
                                    official_name=a.product_name))
            summary["references"] += 1
    return ids


# ---------------------------------------------------------------- CLI

def _master_names(path) -> dict:
    if not path:
        return {}
    from .matching import load_master  # noqa: PLC0415

    return {it.product_id: it.name for it in load_master(path)}


def _run_dir(data_dir: Path, run: str) -> Path:
    runs = data_dir / "runs"
    if run == "latest":
        cands = sorted(p for p in runs.iterdir() if (p / "observations.json").is_file()) if runs.is_dir() else []
        if not cands:
            raise SystemExit(f"{runs} に処理結果（observations.json）が無い")
        return cands[-1]
    return runs / run


def _open_dictionary(data_dir: Path):
    from .dictionary import Dictionary  # noqa: PLC0415 - 担当A の辞書

    return Dictionary(data_dir / "dictionary")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.review", description="SNS POP の確認・承認")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="確認待ちを review.csv / review.html に書き出す")
    e.add_argument("--data", required=True, type=Path)
    e.add_argument("--run", default="latest")
    e.add_argument("--out", required=True, type=Path)
    e.add_argument("--master", type=Path)
    e.add_argument("--include-auto", action="store_true", help="自動採用も抜き取り確認用に出す")
    a = sub.add_parser("apply", help="記入済みの review.csv を取り込む")
    a.add_argument("--data", required=True, type=Path)
    a.add_argument("--csv", required=True, type=Path)
    a.add_argument("--run", help="省略時は書き出し時の review_meta.json の run")
    a.add_argument("--master", type=Path)
    args = p.parse_args(argv)
    master = _master_names(args.master)
    if args.cmd == "export":
        run_dir = _run_dir(args.data, args.run)
        obs = load_observations(run_dir / "observations.json")
        decided = decided_ids((args.data / "approved").with_suffix(".log"))   # 反映済みは再び並べない
        csv_path, html_path = export_queue(obs, data_dir=args.data, out_dir=args.out, master=master,
                                           include_auto=args.include_auto, meta={"run": run_dir.name},
                                           skip_ids=decided)
        print(f"書き出し: {csv_path}\n確認画面: {html_path}")
        return 0
    run = args.run
    if not run:
        meta = args.csv.parent / "review_meta.json"
        run = json.loads(meta.read_text(encoding="utf-8")).get("run") if meta.is_file() else "latest"
    obs = load_observations(_run_dir(args.data, run) / "observations.json")
    by_id = assign_ids(obs)
    if not master:
        print("注意: --master が無いため、修正商品IDは検証できず商品修正は全て誤りになる", file=sys.stderr)
    decisions, errors = load_decisions(args.csv, master_ids=set(master), known_ids=set(by_id))
    summary = apply_decisions(decisions, by_id, dictionary=_open_dictionary(args.data),
                              approved_path=args.data / "approved", master=master, data_dir=args.data)
    errors += summary.pop("errors")
    summary.pop("results", None)
    print(json.dumps(summary, ensure_ascii=False))
    for err in errors:
        print("誤り:", err, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
