"""既存の商品マスタとの照合（名称・別名）と、承認済み参照画像による照合。

確証がない紐付けはしない：完全一致（正規化名・別名）→ 一意な緩い一致の順に試し、候補が
複数・類似品（DX・ハイクラス等）の取り違えの恐れがあれば照合しない（確認待ち）。"""
import csv
import difflib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..normalize import loose_match_key, normalize_name

# 通常版と取り違えやすい語。片方にだけ含まれる候補は採用しない。
_VARIANT = re.compile(r"(DX|デラックス|ハイクラス|強化拡張|スペシャル|プレミアム|セット|ex(?:スタート)?デッキ|"
                      r"コレクション|BOX\s*セット|ジム|ナンバー|リミテッド|プロモ|カートン|EXTRA|PRB|プレミアムブースター)",
                      re.I)


@dataclass(frozen=True)
class MasterItem:
    product_id: str
    name: str
    aliases: tuple
    game_type: str
    product_type: str


def load_master(path) -> list[MasterItem]:
    """master_lookup.csv（商品ID,商品名,商品種別,発売日,別名・表記揺れ,ゲーム,区分,…）または
    sheets 応答の JSON（values）から読む。"""
    path = Path(path)
    if path.suffix == ".json":
        values = json.loads(path.read_text(encoding="utf-8"))["values"]
        head = values[0]
        rows = [dict(zip(head, r + [""] * (len(head) - len(r)))) for r in values[1:]]
        get = lambda r: (r["商品ID"], r["商品名"], r["別名・表記揺れ"], r["ゲーム種別（内部）"], r["商品区分（内部）"])  # noqa: E731
    else:
        with path.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        get = lambda r: (r["商品ID"], r["商品名"], r["別名・表記揺れ"], r["ゲーム"], r["区分"])  # noqa: E731
    items = []
    for r in rows:
        pid, name, aliases, game, kind = get(r)
        if pid and name:
            alias = tuple(a.strip() for a in re.split(r"[、,／/|｜\n]", aliases or "") if a.strip())
            items.append(MasterItem(pid, name, alias, game, kind))
    return items


_TRAILING_CUT = re.compile(r"[…‥・.。\s]+$")
# 対象外の表記を前方一致でも使う最小の長さ。POP は長い名前を途中で省略する（例「※ポケセン段ボール
# 未開封 …」「※ポケセン段ボール未開封 30thカードセ…」）ので、登録済みの対象外の表記で始まる名前も
# 対象外とする。短い表記（汎用語）で広く除外しないよう長さの下限を設ける。逆向き（読んだ名前が
# 対象外の表記の先頭部分）は通常の商品名と区別できないので対象外にしない。
EXCLUDED_PREFIX_MIN = 10


def label_key(text: str) -> str:
    """認識辞書（店舗別の略称・OCR誤り・対象外）の照合キー。normalize_name に加え、空白を除き
    （OCR は空白を落とす）、POP の省略記号（…）・末尾の「.」「・」を除く。"""
    value = re.sub(r"\s+", "", normalize_name(text or ""))
    return _TRAILING_CUT.sub("", value)


def _variant_words(text: str) -> set:
    return {m.group(0).lower() for m in _VARIANT.finditer(text or "")}


class Matcher:
    """aliases: 認識辞書の承認済み {照合キー: 商品ID}（店舗別略称・OCR誤り）。
    excluded: 認識辞書の対象外 {照合キー: 理由}（例 メゾンの9種まとめ商品）。"""

    def __init__(self, items: list[MasterItem], *, aliases: dict | None = None, excluded: dict | None = None):
        self.items = items
        self.aliases = {label_key(k): v for k, v in (aliases or {}).items() if label_key(k)}
        self.excluded = {label_key(k): v for k, v in (excluded or {}).items() if label_key(k)}
        self.exact: dict[str, set] = {}
        self.loose: dict[str, set] = {}
        for it in items:
            for label in (it.name, *it.aliases):
                self.exact.setdefault(normalize_name(label), set()).add(it.product_id)
                key = loose_match_key(label)
                if key:
                    self.loose.setdefault(key, set()).add(it.product_id)
        self.by_id = {it.product_id: it for it in items}

    def match_name(self, raw: str, *, game: str = "") -> tuple[str, str, str]:
        """(product_id, 方法, 理由)。照合できなければ ("", "none", 理由)。"""
        if not raw or len(normalize_name(raw)) < 2:
            return "", "none", "商品名なし"
        key = label_key(raw)
        hit = self.excluded_key(key)
        if hit is not None:
            return "", "excluded", self.excluded[hit] or "対象外"
        pid = self.aliases.get(key)
        if pid:
            item = self.by_id.get(pid)
            if item is None:
                return "", "none", f"認識辞書の商品IDが商品マスタに無い（{pid}）"
            if not game or item.game_type == game:
                return pid, "dictionary", ""
        for method, table, key in (("name", self.exact, normalize_name(raw)),
                                   ("alias", self.loose, loose_match_key(raw))):
            ids = {i for i in table.get(key, set()) if not game or self.by_id[i].game_type == game} if key else set()
            if len(ids) == 1:
                pid = next(iter(ids))
                item = self.by_id[pid]
                if _variant_words(raw) != _variant_words(" ".join((item.name, *item.aliases))) and method == "alias":
                    return "", "none", f"類似品の恐れ（{item.name}）"
                return pid, method, ""
            if len(ids) > 1:
                return "", "none", f"候補が複数（{len(ids)}件）"
        return "", "none", "商品マスタに該当なし"

    def excluded_key(self, key: str) -> str | None:
        """読んだ名前（照合キー）に当たる対象外の表記（完全一致、または十分長い表記の前方一致）。"""
        if key in self.excluded:
            return key
        hits = [k for k in self.excluded if len(k) >= EXCLUDED_PREFIX_MIN and key.startswith(k)]
        return max(hits, key=len) if hits else None

    def candidates_for_name(self, raw: str, k: int = 3) -> list[tuple[str, float]]:
        """確認画面に出す候補（商品ID, 類似度）。表示専用で、自動の紐付けには使わない。"""
        key = label_key(raw)
        if not key:
            return []
        best: dict[str, float] = {}
        labels = [(it.product_id, label) for it in self.items for label in (it.name, *it.aliases)]
        labels += [(pid, label) for label, pid in self.aliases.items()]
        for pid, label in labels:
            other = label_key(label)
            if not other:
                continue
            score = difflib.SequenceMatcher(None, key, other).ratio()
            if score > best.get(pid, -1.0):
                best[pid] = score
        ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:k]
        return [(pid, round(score, 3)) for pid, score in ranked]


class ReferenceIndex:
    """承認済みの商品画像（店舗×商品ID）。未承認の結果は登録しない。

    照合は2段階：全体の特徴量（縮小画像・色・エッジ）で候補を絞り、局所特徴（ORB）の
    幾何学的に整合する対応点の数で同一商品かを確かめる。全体の特徴量だけでは、似た
    デザインの未登録商品を高い類似度で誤って既知の商品に結び付けるため（実証試験で確認）。"""

    MIN_INLIERS = 60      # 同一商品とみなす対応点の最小数（店舗の Parser が上書きする）
    INLIER_RATIO = 1.6    # 1位の対応点数が2位（別商品）の何倍以上か

    def __init__(self, path: Path | None = None):
        self.path = path
        self.entries: list[dict] = []
        if path and Path(path).exists():
            self.entries = json.loads(Path(path).read_text(encoding="utf-8"))

    def add(self, shop_id: str, product_id: str, vector, *, source: str, approved_by: str, crop=None) -> None:
        if not approved_by:
            raise ValueError("承認者のない参照画像は登録しない")
        self.entries.append({"shop_id": shop_id, "product_id": product_id, "vector": [float(v) for v in vector],
                             "source": source, "approved_by": approved_by, "crop": crop})

    def save(self) -> None:
        if self.path:
            data = [{k: v for k, v in e.items() if k != "crop"} for e in self.entries]
            Path(self.path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def candidates(self, shop_id: str, vector, k: int = 3) -> list[tuple[str, float]]:
        """全体の特徴量の類似度が高い商品（商品ID, 類似度）。確認画面の候補表示専用（自動採用には
        best() の局所特徴の確認が必要）。"""
        if vector is None:
            return []
        v = [float(x) for x in vector]
        best: dict[str, float] = {}
        for e in self.entries:
            if e["shop_id"] != shop_id:
                continue
            s = sum(a * b for a, b in zip(v, e["vector"]))
            if s > best.get(e["product_id"], float("-inf")):
                best[e["product_id"]] = s
        ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:k]
        return [(pid, round(score, 4)) for pid, score in ranked]

    def best(self, shop_id: str, vector, *, crop=None, shortlist: int = 12, min_inliers: int | None = None):
        """(product_id, 信頼度0〜1, 理由)。確かめられなければ ("", 値, 理由)。"""
        import numpy as np  # noqa: PLC0415
        v = np.asarray(vector, dtype=np.float32)
        scored: dict[str, list] = {}
        for e in self.entries:
            if e["shop_id"] != shop_id:
                continue
            s = float(np.dot(v, np.asarray(e["vector"], dtype=np.float32)))
            scored.setdefault(e["product_id"], []).append((s, e))
        if not scored:
            return "", 0.0, "参照画像なし"
        ranked = sorted(scored.items(), key=lambda kv: -max(s for s, _ in kv[1]))[:shortlist]
        if crop is None:
            return "", 0.0, "商品画像なし"
        from .imaging import local_match  # noqa: PLC0415
        inl = []
        for pid, items in ranked:
            n = max((local_match(crop, e["crop"]) for _, e in items if e.get("crop") is not None), default=0)
            inl.append((n, pid))
        inl.sort(reverse=True)
        top, pid = inl[0]
        second = inl[1][0] if len(inl) > 1 else 0
        if top < (min_inliers or self.MIN_INLIERS):
            return "", 0.0, f"参照画像と一致しない（対応点{top}）"
        if top < self.INLIER_RATIO * max(second, 1):
            return "", 0.0, f"候補が僅差（対応点{top}／{second}）"
        return pid, min(0.99, 0.6 + top / 100), ""
