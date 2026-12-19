"""認識辞書：目視で確認・承認した認識データの蓄積（店舗別）。

非公開フォルダ（公開リポジトリの外）に置く：
  <root>/dictionary.json      辞書本体（全エントリ・版）
  <root>/crops/<entry_id>.png 参照画像（商品画像の切り出し）

エントリの種類（kind）：
  reference       承認済みの商品画像（特徴量＋切り出し画像）。同じ商品が複数のPOPに無くても登録できる
  alias           店舗別の略称・別名（POPに印字された表記）
  ocr_correction  OCR の誤認識 → 正しい商品（同じ枠の正解を目視で確認したものだけ）
  excluded        対象外データ（例 メゾンの9種まとめ商品。商品マスタには追加しない）
  template        店舗別 POP テンプレート（レイアウト名・検出方法・Parser 版など）

照合に使うのは status=approved のエントリだけ。取り消し（revoke）は削除せず status=revoked で
履歴に残す。変更のたびに version が1つ増える。digest(shop) は店舗の承認済みエントリの要約で、
辞書の更新後に再照合が必要な画像の判定に使う（同じ digest なら再照合しない）。"""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .matching import ReferenceIndex, label_key

JST = timezone(timedelta(hours=9))
KINDS = ("reference", "alias", "ocr_correction", "excluded", "template")
STATUSES = ("approved", "pending", "revoked")
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _now() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Dictionary:
    FILE = "dictionary.json"

    def __init__(self, root, *, master_ids: set | None = None, autosave: bool = True,
                 allow_inside_repo: bool = False):
        self.root = Path(root)
        resolved = self.root.resolve()
        if not allow_inside_repo and (resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents):
            raise ValueError("認識辞書は非公開フォルダに置く（公開リポジトリの中には置かない）")
        self.master_ids = set(master_ids) if master_ids is not None else None
        self.autosave = autosave
        self.version = 0
        self._entries: list[dict] = []
        path = self.root / self.FILE
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.version = int(data.get("version", 0))
            self._entries = list(data.get("entries", []))
        self._seq = len(self._entries)

    # --- 保存 ---
    def save(self) -> None:
        data = {"format": 1, "version": self.version, "saved_at": _now(), "entries": self._entries}
        _atomic_write(self.root / self.FILE, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))

    def _changed(self) -> None:
        self.version += 1
        if self.autosave:
            self.save()

    # --- 登録 ---
    def _check(self, *, kind, shop_id, product_id, reviewer, status, need_product=True):
        if kind not in KINDS:
            raise ValueError(f"不明な種類: {kind}")
        if status not in ("approved", "pending"):
            raise ValueError(f"登録時の状態は approved/pending のみ: {status}")
        if not shop_id:
            raise ValueError("店舗IDがない")
        if status == "approved" and not (reviewer or "").strip():
            raise ValueError("確認者のない承認は登録しない")
        if need_product:
            if not product_id:
                raise ValueError("商品IDがない")
            if self.master_ids is not None and product_id not in self.master_ids:
                raise ValueError(f"商品マスタに無い商品ID: {product_id}")

    def find(self, *, kind, shop_id, product_id="", label="", source="") -> dict | None:
        """同じ内容のエントリ（取り消し済みも含む）。再登録で重複させない・取り消したものを
        自動で復活させないために使う。"""
        key = label_key(label)
        for e in self._entries:
            if (e["kind"] == kind and e["shop_id"] == shop_id and e.get("product_id", "") == product_id
                    and e.get("label_key", "") == key and e.get("source", "") == source):
                return e
        return None

    def _add(self, **fields) -> str:
        existing = self.find(kind=fields["kind"], shop_id=fields["shop_id"],
                             product_id=fields.get("product_id", ""), label=fields.get("label", ""),
                             source=fields.get("source", ""))
        if existing is not None:
            return existing["id"]
        self._seq += 1
        entry_id = f"{fields['shop_id']}-{fields['kind']}-{self._seq:05d}"
        while any(e["id"] == entry_id for e in self._entries):
            self._seq += 1
            entry_id = f"{fields['shop_id']}-{fields['kind']}-{self._seq:05d}"
        entry = {"id": entry_id, "kind": "", "shop_id": "", "product_id": "", "official_name": "",
                 "label": "", "label_key": label_key(fields.get("label", "")), "crop_path": "", "vector": None,
                 "source": "", "evidence": "", "reviewer": "", "status": "approved", "reason": "", "info": None,
                 "registered_at": _now(), "version_added": self.version + 1, "revoked_at": "",
                 "revoked_by": "", "revoke_reason": ""}
        entry.update(fields)
        entry["id"] = entry_id
        self._entries.append(entry)
        return entry_id

    def add_reference(self, *, shop_id, product_id, crop, vector, source, evidence, reviewer,
                      status="approved", official_name="") -> str:
        self._check(kind="reference", shop_id=shop_id, product_id=product_id, reviewer=reviewer, status=status)
        if crop is None or vector is None:
            raise ValueError("商品画像・特徴量のない参照画像は登録しない")
        existing = self.find(kind="reference", shop_id=shop_id, product_id=product_id, source=source)
        if existing is not None:
            return existing["id"]
        entry_id = self._add(kind="reference", shop_id=shop_id, product_id=product_id, official_name=official_name,
                             vector=[float(v) for v in vector], source=source, evidence=evidence,
                             reviewer=reviewer, status=status)
        import cv2  # noqa: PLC0415
        ok, buf = cv2.imencode(".png", crop)
        if not ok:
            self._entries.pop()
            raise ValueError("商品画像を保存できない")
        rel = f"crops/{entry_id}.png"
        _atomic_write(self.root / rel, buf.tobytes())
        self._entries[-1]["crop_path"] = rel
        self._changed()
        return entry_id

    def add_alias(self, *, shop_id, label, product_id, kind="alias", source="", evidence="", reviewer,
                  status="approved", official_name="") -> str:
        if kind not in ("alias", "ocr_correction"):
            raise ValueError(f"略称の種類は alias / ocr_correction: {kind}")
        self._check(kind=kind, shop_id=shop_id, product_id=product_id, reviewer=reviewer, status=status)
        if len(label_key(label)) < 2:
            raise ValueError("表記が短すぎる（2文字未満）")
        n = len(self._entries)
        entry_id = self._add(kind=kind, shop_id=shop_id, label=label, product_id=product_id,
                             official_name=official_name, source=source, evidence=evidence,
                             reviewer=reviewer, status=status)
        if len(self._entries) > n:
            self._changed()
        return entry_id

    def add_excluded(self, *, shop_id, label, reason, reviewer, source="") -> str:
        self._check(kind="excluded", shop_id=shop_id, product_id="", reviewer=reviewer, status="approved",
                    need_product=False)
        if len(label_key(label)) < 2:
            raise ValueError("表記が短すぎる（2文字未満）")
        n = len(self._entries)
        entry_id = self._add(kind="excluded", shop_id=shop_id, label=label, reason=reason, source=source,
                             evidence=reason, reviewer=reviewer)
        if len(self._entries) > n:
            self._changed()
        return entry_id

    def add_template(self, *, shop_id, name, info: dict, reviewer) -> str:
        self._check(kind="template", shop_id=shop_id, product_id="", reviewer=reviewer, status="approved",
                    need_product=False)
        n = len(self._entries)
        entry_id = self._add(kind="template", shop_id=shop_id, label=name, info=dict(info), reviewer=reviewer)
        if len(self._entries) > n:
            self._changed()
        return entry_id

    def import_entry(self, src: dict, *, crop_png: bytes | None, provenance: dict) -> tuple[str, bool]:
        """別の辞書の承認済みエントリを引き継ぐ（評価用辞書 → 運用辞書）。(エントリID, 追加したか)。
        商品ID・表記・出典・根拠・確認者は元のまま（商品IDを作らない）。同じ内容（取り消し済みを含む）が
        既にあれば追加しない（再実行しても重複せず、取り消したものを復活させない）。"""
        kind, shop = src.get("kind", ""), src.get("shop_id", "")
        self._check(kind=kind, shop_id=shop, product_id=src.get("product_id", ""), reviewer=src.get("reviewer", ""),
                    status="approved", need_product=kind in ("reference", "alias", "ocr_correction"))
        if kind in ("alias", "ocr_correction", "excluded") and len(label_key(src.get("label", ""))) < 2:
            raise ValueError("表記が短すぎる（2文字未満）")
        if kind == "reference" and (not crop_png or not src.get("vector")):
            raise ValueError("商品画像・特徴量のない参照画像は引き継がない")
        existing = self.find(kind=kind, shop_id=shop, product_id=src.get("product_id", ""),
                             label=src.get("label", ""), source=src.get("source", ""))
        if existing is not None:
            return existing["id"], False
        fields = {k: src.get(k, "") for k in ("kind", "shop_id", "product_id", "official_name", "label", "source",
                                              "evidence", "reviewer", "reason")}
        fields.update(info=src.get("info"), status="approved", seeded_from=dict(provenance),
                      vector=[float(v) for v in src["vector"]] if src.get("vector") else None)
        entry_id = self._add(**fields)
        if kind == "reference":
            rel = f"crops/{entry_id}.png"
            _atomic_write(self.root / rel, crop_png)
            self._entries[-1]["crop_path"] = rel
        self._changed()
        return entry_id, True

    def revoke(self, entry_id, *, reviewer, reason) -> None:
        """誤って登録したデータの取り消し（削除せず履歴に残す）。"""
        if not (reviewer or "").strip():
            raise ValueError("確認者のない取り消しはしない")
        entry = next((e for e in self._entries if e["id"] == entry_id), None)
        if entry is None:
            raise KeyError(entry_id)
        if entry["status"] == "revoked":
            return
        entry.update(status="revoked", revoked_at=_now(), revoked_by=reviewer, revoke_reason=reason,
                     version_revoked=self.version + 1)
        self._changed()

    # --- 参照 ---
    def is_revoked(self, entry_id) -> bool:
        """取り消し済みのエントリか（確認画面の再承認で、取り消し済みの登録を新しい登録にするのに使う）。"""
        return any(e["id"] == entry_id and e["status"] == "revoked" for e in self._entries)

    def entries(self, shop_id=None, status=None) -> list[dict]:
        return [dict(e) for e in self._entries
                if (shop_id is None or e["shop_id"] == shop_id) and (status is None or e["status"] == status)]

    def _approved(self, shop_id, *kinds):
        return [e for e in self._entries if e["shop_id"] == shop_id and e["status"] == "approved"
                and e["kind"] in kinds]

    def _active_labels(self, shop_id, *kinds):
        """承認済みの表記エントリ（略称・OCR誤り・対象外）。ただし同じ表記→同じ商品（対象外は同じ表記）の
        エントリが取り消された場合、その取り消しより前に登録された同じ内容のエントリも使わない
        （出典違いで同じ表記が複数登録されていても、1件の取り消しで表記ごと無効にする）。
        取り消しの後に改めて承認された登録は有効。"""
        kinds_group = {"alias": "label", "ocr_correction": "label", "excluded": "excluded"}
        revoked: dict[tuple, int] = {}
        for e in self._entries:
            if e["shop_id"] == shop_id and e["status"] == "revoked" and e["kind"] in kinds:
                key = (kinds_group[e["kind"]], e.get("label_key", ""), e.get("product_id", ""))
                at = int(e.get("version_revoked") or 10 ** 9)   # 版の記録が無い古い取り消しは全てに効かせる
                revoked[key] = max(revoked.get(key, 0), at)
        out = []
        for e in self._approved(shop_id, *kinds):
            key = (kinds_group[e["kind"]], e.get("label_key", ""), e.get("product_id", ""))
            if key in revoked and int(e.get("version_added") or 0) <= revoked[key]:
                continue
            out.append(e)
        return out

    def references(self, shop_id) -> ReferenceIndex:
        """承認済みの参照画像だけ（切り出し画像を読み込む）。"""
        refs = ReferenceIndex()
        entries = self._approved(shop_id, "reference")
        if not entries:
            return refs
        import cv2  # noqa: PLC0415
        for e in entries:
            crop = cv2.imread(str(self.root / e["crop_path"]), cv2.IMREAD_COLOR) if e.get("crop_path") else None
            refs.add(shop_id, e["product_id"], e["vector"], source=e["source"], approved_by=e["reviewer"], crop=crop)
            refs.entries[-1]["entry_id"] = e["id"]
        return refs

    def aliases(self, shop_id) -> dict:
        """{照合キー: 商品ID}。同じ表記が別々の商品に登録されていれば、その表記は使わない（確認待ち）。"""
        out: dict[str, str] = {}
        conflict = set()
        for e in self._active_labels(shop_id, "alias", "ocr_correction"):
            key = e["label_key"]
            if key in out and out[key] != e["product_id"]:
                conflict.add(key)
            out.setdefault(key, e["product_id"])
        excluded = self.excluded(shop_id)
        return {k: v for k, v in out.items() if k not in conflict and k not in excluded}

    def excluded(self, shop_id) -> dict:
        return {e["label_key"]: e.get("reason", "") or "対象外" for e in self._active_labels(shop_id, "excluded")}

    def templates(self, shop_id) -> list[dict]:
        return [dict(e) for e in self._approved(shop_id, "template")]

    def digest(self, shop_id) -> str:
        """店舗の承認済みエントリの要約（16桁）。照合結果に記録し、変わった店舗の画像だけ再照合する。"""
        items = sorted((e["id"], e["kind"], e.get("product_id", ""), e.get("label_key", ""))
                       for e in self._entries if e["shop_id"] == shop_id and e["status"] == "approved")
        return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]

    def counts(self, shop_id=None) -> dict:
        out: dict = {}
        for e in self._entries:
            if shop_id is None or e["shop_id"] == shop_id:
                key = f"{e['shop_id']}/{e['kind']}/{e['status']}"
                out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items()))
