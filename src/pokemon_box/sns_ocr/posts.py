"""投稿（X の投稿URL・本文・投稿日時）の手動取り込みと、本文からの状態・買取条件の抽出。

X へは自動アクセスしない。担当者が投稿を開き、画像を保存して本文をコピーし、店舗フォルダの
posts.csv に記録する（CLI の add を使うか、表計算ソフトで直接編集）。

  <inbox>/<shop_id>/画像.jpg …
  <inbox>/<shop_id>/posts.csv   見出し image,post_url,post_id,posted_at,post_text（UTF-8）

1投稿に画像が複数あるときは、画像ごとに1行（post_url・post_id・本文が同じ行が並ぶ）。

本文からの抽出（extract）の原則：
* 状態は本文に書かれた語だけで決める。価格から推測しない。書かれていなければ ""（unknown）。
* 矛盾する状態（シュリンクありとなしなど）が、どの商品のことか分からない形で書かれていれば ""。
  ただし「シュリンクなしは減額」のような条件の文の中の語は、状態ではなく買取条件として扱う。
* 「未開封」だけなら unopened（sealed には読み替えない。比較してよいかは比較側が決める）。
* 語の判定は既存の SNS 本文取込（sns_intake.py）・状態の別名（normalize.py）と同じ語彙を使う。
"""
import argparse
import csv
import json
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..sns_intake import _LIMITED, _SEALED, _STOPPED, _STORE_ONLY, _UNSEALED

JST = timezone(timedelta(hours=9))
POSTS_FILE = "posts.csv"
POST_FIELDS = ("image", "post_url", "post_id", "posted_at", "post_text")
_STATUS_ID = re.compile(r"/status(?:es)?/(\d+)")


class PostError(ValueError):
    """入力の誤り（推測で補わずに止める）。"""


@dataclass(frozen=True)
class PostMeta:
    image: str
    post_url: str
    post_id: str
    posted_at: str     # ISO 8601（タイムゾーン付き）
    post_text: str


# ---------------------------------------------------------------- 入力の正規化

def post_id_from_url(url: str) -> str:
    """https://x.com/<user>/status/<数字> の数字。見つからなければ ""。"""
    m = _STATUS_ID.search(url or "")
    return m.group(1) if m else ""


_X_STYLE = re.compile(r"^(?P<ampm>午前|午後)?\s*(?P<h>\d{1,2}):(?P<m>\d{2})\s*[·・]\s*"
                      r"(?P<y>\d{4})年(?P<mo>\d{1,2})月(?P<d>\d{1,2})日$")
_JA_DATE = re.compile(r"^(?P<y>\d{4})[年/.\-](?P<mo>\d{1,2})[月/.\-](?P<d>\d{1,2})日?"
                      r"(?:\s*[（(][^）)]*[）)])?(?P<rest>.*)$")


def parse_posted_at(text: str) -> str:
    """投稿日時を ISO 8601 に。タイムゾーンが無ければ日本時間（+09:00）。
    時刻（時:分）の無いもの・読めないものはエラー（推測しない）。"""
    raw = unicodedata.normalize("NFKC", (text or "")).strip()
    if not raw:
        raise PostError("投稿日時が空です")
    m = _X_STYLE.match(raw)
    if re.match(r"^\d{4}-\d{2}-\d{2}T", raw):
        pass    # ISO 8601 はそのまま
    elif m:   # X の表示形式「午後12:40 · 2026年12月19日」
        h = int(m["h"])
        if m["ampm"] == "午後" and h < 12:
            h += 12
        elif m["ampm"] == "午前" and h == 12:
            h = 0
        raw = f"{m['y']}-{int(m['mo']):02d}-{int(m['d']):02d} {h:02d}:{m['m']}"
    else:
        m = _JA_DATE.match(raw)
        if m:
            rest = m["rest"].strip()
            rest = re.sub(r"^(\d{1,2})時(\d{1,2})分?$", r"\1:\2", rest)
            rest = re.sub(r"^(\d{1,2}):(\d{2})", lambda t: f"{int(t[1]):02d}:{t[2]}", rest)
            raw = f"{m['y']}-{int(m['mo']):02d}-{int(m['d']):02d} {rest}".strip()
    if not re.search(r"\d{1,2}:\d{2}", raw):
        raise PostError(f"投稿日時に時刻（時:分）がありません：{text!r}")
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise PostError(f"投稿日時を読めません：{text!r}") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=JST)
    return value.isoformat(timespec="seconds")


# ---------------------------------------------------------------- posts.csv の読み書き

def load_posts(shop_dir: Path) -> dict[str, PostMeta]:
    path = Path(shop_dir) / POSTS_FILE
    if not path.exists():
        return {}
    out = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            image = (row.get("image") or "").strip()
            if not image:
                continue
            out[image] = PostMeta(image, (row.get("post_url") or "").strip(),
                                  (row.get("post_id") or "").strip(),
                                  (row.get("posted_at") or "").strip(), row.get("post_text") or "")
    return out


def _write_posts(shop_dir: Path, posts: dict[str, PostMeta]) -> Path:
    """一時ファイルに書いてから置き換える（途中で止まっても元の posts.csv は壊れない）。"""
    path = Path(shop_dir) / POSTS_FILE
    fd, tmp = tempfile.mkstemp(prefix=".posts.", suffix=".tmp", dir=shop_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=POST_FIELDS)
            writer.writeheader()
            for image in sorted(posts):
                writer.writerow(asdict(posts[image]))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def add_post(shop_dir: Path, *, image: str, post_url: str, posted_at: str = "",
             post_text: str = "", post_id: str = "") -> PostMeta:
    """画像1枚の投稿情報を追加（同じ画像の行があれば置き換え）。

    同じ投稿（post_id が同じ）の行が既にあれば、省略した投稿日時・本文はその行から引き継ぐ。
    同じ投稿なのに投稿日時が食い違う場合はエラー。"""
    shop_dir = Path(shop_dir)
    if not shop_dir.is_dir():
        raise PostError(f"店舗フォルダがありません：{shop_dir}")
    image = (image or "").strip()
    if not image or Path(image).name != image or image.startswith("."):
        raise PostError(f"画像はファイル名だけで指定してください：{image!r}")
    if image == POSTS_FILE or not (shop_dir / image).is_file():
        raise PostError(f"画像ファイルが店舗フォルダにありません：{image}")
    post_url = (post_url or "").strip()
    if not post_url:
        raise PostError("投稿URLが空です")
    from_url = post_id_from_url(post_url)
    post_id = (post_id or "").strip()
    if post_id and from_url and post_id != from_url:
        raise PostError(f"投稿IDがURLと一致しません：{post_id} / {from_url}")
    post_id = post_id or from_url
    posts = load_posts(shop_dir)
    same = next((p for p in posts.values() if p.image != image and
                 ((post_id and p.post_id == post_id) or p.post_url == post_url)), None)
    if posted_at:
        posted_at = parse_posted_at(posted_at)
    elif same and same.posted_at:
        posted_at = same.posted_at
    else:
        raise PostError("投稿日時がありません（同じ投稿の登録済みの行もありません）")
    if same and same.posted_at and same.posted_at != posted_at:
        raise PostError(f"同じ投稿の投稿日時が登録済みの行（{same.image}：{same.posted_at}）と違います")
    if not post_text and same:
        post_text = same.post_text
    meta = PostMeta(image, post_url, post_id, posted_at, post_text)
    posts[image] = meta
    _write_posts(shop_dir, posts)
    return meta


# ---------------------------------------------------------------- 本文からの抽出

# 状態の語（シュリンクは既存の sns_intake と同じ正規表現。テープは normalize.py の別名と同じ語）
_TAPE_ON = re.compile(r"テープ(?:付き?|あり|有り?|未カット|未切断)")
_TAPE_CUT = re.compile(r"テープ(?:カット|切れ|切り|開封)(?:済み?|品|あり)?")
_UNOPENED = re.compile(r"未開封")
_OPENED = re.compile(r"(?<!未)開封(?:済み?|品)")
# 状態を決めない言い回し（「シュリンク有無」は _SEALED の「シュリンク有」に当たるため先に消す）
_NEUTRAL = re.compile(r"シュリンク(?:の)?有無|シュリ(?:の)?有無|テープ(?:の)?有無|"
                      r"再シュリンク|シュリンク(?:あり|付き?)?(?:・|/|、|や|と|or)シュリンク?(?:なし|無し?)|"
                      r"シュリ(?:ンク)?(?:あり|有り?|付き?)\s*(?:・|/|／|、|や|と|or|\s)\s*(?:シュリ(?:ンク)?)?(?:なし|無し?)")
# 条件の文（この中の状態の語は「状態」ではなく買取条件）
_EXCEPT = re.compile(r"減額|不可|お断り|対象外|できません|出来ません|致しかねます|いたしかねます|"
                     r"別途|応相談|要相談|下がります|低く|警察|お控え|ご遠慮|"
                     r"(?:なし|無し?|カット|切れ)(?:の)?場合|引き|[-−ー－‐]\s*[0-9０-９,，]+\s*円?|マイナス|でも|ＯＫ|OK")
_CLAUSE = re.compile(r"[。\n！!？?、,，；;※]+")
_STATE_FAMILY = (("sealed", _SEALED, "shrink"), ("unsealed", _UNSEALED, "shrink"),
                 ("tape_cut", _TAPE_CUT, "tape"), ("unopened_tape", _TAPE_ON, "tape"))

# 買取条件（表記の揺れを1つの名前にまとめる）
_CONDITION_NOTES = (
    ("店頭限定", _STORE_ONLY),
    ("郵送買取可", re.compile(r"郵送(?:買取)?(?:可|OK|も受付|も対応)")),
    ("郵送不可", re.compile(r"郵送(?:買取)?(?:不可|NG|は受け付けておりません|対象外)")),
    ("状態により減額", re.compile(r"状態(?:に|次第)[^。\n]{0,12}減額|減額(?:の場合|あり|する場合|となる場合)")),
    ("状態により変動", re.compile(r"状態[^。\n]{0,16}(?:変動|異なる|前後)")),
    ("期間限定", re.compile(r"期間限定|\d{1,2}/\d{1,2}\s*(?:まで|迄)|(?:週末|土日)限定")),
    ("本日限り", re.compile(r"本日限り|本日のみ|今日(?:限り|のみ)")),
    ("数量限定", _LIMITED),
    ("一部買取停止", _STOPPED),
    ("強化買取", re.compile(r"強化買取|買取強化|pick\s*up|ピックアップ", re.I)),
    ("予告なく変更あり", re.compile(r"予告な(?:く|しに?)[^。\n]{0,10}(?:変更|終了)")),
)

# POP・更新の日付（「12/19更新」「12月19日 時点」「2026.12.19 の買取価格」など）
_DATE = re.compile(r"(?:(?P<y>\d{4})\s*[年/.\-]\s*)?(?P<mo>\d{1,2})\s*(?:月|/|\.)\s*(?P<d>\d{1,2})\s*日?"
                   r"\s*(?:[（(][^）)]{1,3}[）)])?\s*(?:の\s*)?"
                   r"(?=更新|時点|現在|買取(?:価格|表)?|価格|版|最新)")
_TODAY = re.compile(r"(?:本日|今日)(?:の\s*)?(?:更新|時点|現在|買取|価格|ポスト|投稿|限り|のみ)")


def _posted_date(posted_at: str) -> date | None:
    if not posted_at:
        return None
    try:
        return datetime.fromisoformat(posted_at).astimezone(JST).date()
    except ValueError:
        return None


def _pop_date(flat: str, posted_at: str, notes: list) -> str:
    posted = _posted_date(posted_at)
    found = set()
    for m in _DATE.finditer(flat):
        mo, d = int(m["mo"]), int(m["d"])
        if m["y"]:
            year = int(m["y"])
        elif posted:
            year = posted.year
            try:
                if date(year, mo, d) > posted + timedelta(days=1):   # 年末年始：1/2 の投稿に「12/31更新」
                    year -= 1
            except ValueError:
                pass
        else:
            notes.append(f"日付「{m.group(0).strip()}」の年が分からない（投稿日時なし）")
            continue
        try:
            found.add(date(year, mo, d))
        except ValueError:
            notes.append(f"日付「{m.group(0).strip()}」は存在しない日付")
    if _TODAY.search(flat):
        if posted:
            found.add(posted)
        else:
            notes.append("「本日」の記載があるが投稿日時がない")
    if len(found) > 1:
        notes.append("本文に別々の掲載日がある（" + "・".join(sorted(map(str, found))) + "）")
        return ""
    return next(iter(found)).isoformat() if found else ""


def _clauses(flat: str):
    for part in _CLAUSE.split(flat):
        part = part.strip()
        if part:
            yield part


def extract(post_text: str, *, shop_id: str, game_hint: str = "", posted_at: str = "") -> dict:
    """投稿本文から状態（condition_hint）・根拠（condition_text）・買取条件・掲載日を取り出す。

    posted_at は「本日」や年の省略された日付の解釈にだけ使う（無ければ日付は空のまま）。"""
    flat = unicodedata.normalize("NFKC", post_text or "")
    notes: list[str] = []
    stated: dict[str, list[str]] = {}     # 状態 → 根拠の語（条件の文以外で書かれたもの）
    conditions: list[str] = []
    unopened_words, opened_words = [], []
    for clause in _clauses(flat):
        neutral = _NEUTRAL.search(clause)
        body = _NEUTRAL.sub(" ", clause)
        exception = bool(_EXCEPT.search(body))
        if neutral and not exception:
            notes.append(f"状態を特定しない記載「{neutral.group(0)}」")
        for key, pattern, _family in _STATE_FAMILY:
            for m in pattern.finditer(body):
                if exception:
                    conditions.append(clause[:40])
                else:
                    stated.setdefault(key, []).append(m.group(0))
            body = pattern.sub(" ", body) if key in ("unsealed", "tape_cut") else body
        if not exception:
            unopened_words += _UNOPENED.findall(body)
            opened_words += _OPENED.findall(body)
        elif _OPENED.search(body):
            conditions.append(clause[:40])
    hint, text = "", ""
    shrink = [k for k in ("sealed", "unsealed") if k in stated]
    tape = [k for k in ("unopened_tape", "tape_cut") if k in stated]
    if len(shrink) > 1:
        notes.append("シュリンクあり・なしの両方の記載があり、どの商品か分からない（unknown）")
    elif len(tape) > 1:
        notes.append("テープ付き・テープカットの両方の記載があり、どの商品か分からない（unknown）")
    elif opened_words:
        notes.append(f"開封品の記載「{opened_words[0]}」があり、状態を1つに決められない（unknown）")
    elif shrink and tape:
        if game_hint == "pokemon":
            tape = []
        elif game_hint == "one_piece":
            shrink = []
        else:
            notes.append("シュリンクとテープの両方の記載があり、ゲームが分からない（unknown）")
    if not any(n.endswith("（unknown）") for n in notes):
        if shrink:
            hint, text = shrink[0], stated[shrink[0]][0]
        elif tape:
            word = stated[tape[0]][0]
            if tape[0] == "unopened_tape":
                hint, text = "unopened", word if word.startswith("テープ付") else f"テープ付き（{word}）"
            else:
                hint, text = "tape_cut", word
        elif unopened_words:
            hint, text = "unopened", unopened_words[0]
    for name, pattern in _CONDITION_NOTES:
        if pattern.search(flat) and name not in conditions:
            conditions.append(name)
    if "状態により減額" in conditions and "状態により変動" in conditions:
        conditions.remove("状態により変動")
    seen, joined = set(), []
    for c in conditions:
        if c not in seen:
            seen.add(c)
            joined.append(c)
    return {"condition_hint": hint, "condition_text": text, "conditions_note": "／".join(joined),
            "pop_date": _pop_date(flat, posted_at, notes), "notes": notes, "shop_id": shop_id}


# ---------------------------------------------------------------- 認識処理（engine）への受け渡し

def _meta(post: PostMeta, shop_id: str, game_hint: str) -> dict:
    """posts.csv を表計算ソフトで直接編集した場合も、投稿日時はここで検証して日本時間の ISO に
    そろえる（時刻なし・読めない日時は推測せず空にし、posted_at_error に理由を残す）。"""
    posted_at, error = "", ""
    if post.posted_at:
        try:
            posted_at = datetime.fromisoformat(parse_posted_at(post.posted_at)).astimezone(JST) \
                .isoformat(timespec="seconds")
        except PostError as exc:
            error = str(exc)
    meta = extract(post.post_text, shop_id=shop_id, game_hint=game_hint, posted_at=posted_at)
    meta.pop("shop_id", None)
    meta.update(posted_at=posted_at, post_id=post.post_id, source_url=post.post_url,
                post_text=post.post_text)
    if error:
        meta["posted_at_error"] = error
    return meta


def meta_for_image(shop_dir: Path, image_name: str, *, game_hint: str = "") -> dict:
    """engine の meta 引数の1画像分（ctx.meta）。投稿が未登録なら {}（状態・日付は unknown のまま）。"""
    post = load_posts(shop_dir).get(image_name)
    return _meta(post, Path(shop_dir).name, game_hint) if post else {}


def meta_map(shop_dir: Path, *, game_hint: str = "") -> dict[str, dict]:
    """{画像名: meta}。engine.run_store(..., meta=meta_map(shop_dir)) にそのまま渡せる。"""
    shop_id = Path(shop_dir).name
    return {name: _meta(p, shop_id, game_hint) for name, p in load_posts(shop_dir).items()}


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.posts",
                                 description="SNS 投稿（URL・本文・投稿日時）の手動登録")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="画像1枚の投稿情報を登録・更新")
    add.add_argument("--dir", required=True, type=Path, help="店舗フォルダ <inbox>/<shop_id>")
    add.add_argument("--image", required=True)
    add.add_argument("--url", required=True)
    add.add_argument("--posted-at", default="", help="例 \"2026-12-19 12:40\"（ゾーン省略時は日本時間）")
    add.add_argument("--post-id", default="")
    text = add.add_mutually_exclusive_group()
    text.add_argument("--text", default="")
    text.add_argument("--text-file", type=Path)
    show = sub.add_parser("show", help="登録済みの投稿と抽出結果を表示")
    show.add_argument("--dir", required=True, type=Path)
    show.add_argument("--game", default="", help="pokemon / one_piece（シュリンクとテープの両方がある本文用）")
    show.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "add":
            body = args.text_file.read_text(encoding="utf-8") if args.text_file else args.text
            meta = add_post(args.dir, image=args.image, post_url=args.url, posted_at=args.posted_at,
                            post_text=body, post_id=args.post_id)
            print(f"登録：{meta.image}  投稿ID {meta.post_id or '（なし）'}  {meta.posted_at}")
            found = _meta(meta, Path(args.dir).name, "")
            print(f"  状態 {found['condition_hint'] or 'unknown'}  条件 {found['conditions_note'] or '－'}"
                  f"  掲載日 {found['pop_date'] or '－'}")
            return 0
        metas = meta_map(args.dir, game_hint=args.game)
        if args.json:
            print(json.dumps(metas, ensure_ascii=False, indent=2))
            return 0
        if not metas:
            print("登録済みの投稿はありません")
        for name, m in metas.items():
            print(f"{name}\t{m['post_id'] or '－'}\t{m['posted_at']}\t状態 {m['condition_hint'] or 'unknown'}"
                  f"（{m['condition_text'] or '記載なし'}）\t条件 {m['conditions_note'] or '－'}"
                  f"\t掲載日 {m['pop_date'] or '－'}" + (f"\t注記 {'／'.join(m['notes'])}" if m["notes"] else ""))
        return 0
    except (PostError, OSError) as exc:
        print(f"エラー：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
