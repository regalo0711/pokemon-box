"""Tesseract OCR の呼び出しと、価格文字列の解釈（解釈部分は標準ライブラリのみ）。

実行ファイルは環境変数 SNS_OCR_TESSERACT（無ければ PATH の tesseract）、言語データは
TESSDATA_PREFIX。GitHub Actions では apt の tesseract-ocr / tesseract-ocr-jpn を想定。
"""
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata

from .models import Availability

PRICE_MIN, PRICE_MAX = 100, 10_000_000   # 安全上限1,000万円（既存の safety と同じ）
_STOP = re.compile(r"[×✕✖xX]|買取停止|停止|SOLD|sold")
_DASH = re.compile(r"^[\-‐‑–—―ー－ｰ]+$")


def tesseract_path() -> str:
    path = os.environ.get("SNS_OCR_TESSERACT") or shutil.which("tesseract")
    if not path:
        raise RuntimeError("tesseract が見つかりません（SNS_OCR_TESSERACT を設定）")
    return path


def run_tesseract(image, *, lang: str = "eng", psm: int = 7, whitelist: str = "",
                  timeout: float = 20.0) -> tuple[str, float]:
    """(文字列, 平均信頼度0〜1)。画像は OpenCV の配列。途中停止はタイムアウトで打ち切る。"""
    import cv2  # noqa: PLC0415
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.png")
        cv2.imwrite(src, image)
        cmd = [tesseract_path(), src, "stdout", "-l", lang, "--psm", str(psm),
               "-c", "tessedit_create_tsv=1"]
        if whitelist:
            cmd += ["-c", f"tessedit_char_whitelist={whitelist}"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    words, confs = [], []
    if out.returncode != 0:
        raise RuntimeError(f"tesseract 失敗（{out.returncode}）: {out.stderr.strip()[:200]}")
    for line in out.stdout.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 12 and parts[11].strip():
            words.append(parts[11])
            try:
                confs.append(max(0.0, float(parts[10])) / 100)
            except ValueError:
                pass
    text = "".join(words) if lang.startswith("jpn") else " ".join(words)
    return text, (sum(confs) / len(confs) if confs else 0.0)


def parse_price(text: str) -> tuple[int | None, Availability, str]:
    """OCR 文字列 → (価格, 状態, 理由)。0円には絶対に変換しない。

    「×」→ stopped、「―」→ undetermined、空 → no_price。数字は桁区切りの位置も確認し、
    "12,50" のような区切りの崩れ・範囲外は価格にせず理由を返す（確認待ちにする）。"""
    raw = unicodedata.normalize("NFKC", text or "").strip()
    compact = re.sub(r"\s+", "", raw)
    if not compact:
        return None, Availability.NO_PRICE, ""
    if _DASH.fullmatch(compact):
        return None, Availability.UNDETERMINED, ""
    digits_part = re.sub(r"[¥￥円,.\s]", "", compact)
    if _STOP.search(compact) and not re.search(r"\d{3,}", digits_part):
        return None, Availability.STOPPED, ""
    m = re.search(r"\d[\d,.]*\d|\d", compact)
    if not m:
        return None, Availability.UNDETERMINED, "数字なし"
    token = m.group(0)
    if re.search(r"[,.]", token):
        groups = re.split(r"[,.]", token)
        if not (1 <= len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:])):
            return None, Availability.UNDETERMINED, f"桁区切りの崩れ（{token}）"
    value = int(re.sub(r"[,.]", "", token))
    if not PRICE_MIN <= value <= PRICE_MAX:
        return None, Availability.UNDETERMINED, f"範囲外の価格（{value}）"
    if value % 10:
        return value, Availability.AVAILABLE, f"1の位が0でない（{value}、桁の誤認識の疑い）"
    return value, Availability.AVAILABLE, ""


def ocr_words(image, *, lang: str = "jpn", psm: int = 11, timeout: float = 60.0) -> list[dict]:
    """全体OCR：語ごとの {text, x, y, w, h, conf, line}（line はブロック・段落・行の番号）。"""
    import cv2  # noqa: PLC0415
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.png")
        cv2.imwrite(src, image)
        out = subprocess.run([tesseract_path(), src, "stdout", "-l", lang, "--psm", str(psm),
                              "-c", "tessedit_create_tsv=1"], capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"tesseract 失敗（{out.returncode}）: {out.stderr.strip()[:200]}")
    words = []
    for line in out.stdout.splitlines()[1:]:
        p = line.split("\t")
        if len(p) == 12 and p[11].strip():
            words.append({"text": p[11], "x": int(p[6]), "y": int(p[7]), "w": int(p[8]), "h": int(p[9]),
                          "conf": max(0.0, float(p[10])) / 100, "line": (int(p[2]), int(p[3]), int(p[4]))})
    return words


def lines(words: list[dict]) -> list[dict]:
    """語を Tesseract の行単位にまとめる：{text, x, y, w, h, conf, words}。"""
    groups: dict = {}
    for w in words:
        groups.setdefault(w["line"], []).append(w)
    out = []
    for ws in groups.values():
        ws.sort(key=lambda w: w["x"])
        x0, y0 = min(w["x"] for w in ws), min(w["y"] for w in ws)
        x1, y1 = max(w["x"] + w["w"] for w in ws), max(w["y"] + w["h"] for w in ws)
        out.append({"text": "".join(w["text"] for w in ws), "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                    "conf": sum(w["conf"] for w in ws) / len(ws), "words": ws})
    return sorted(out, key=lambda l: (l["y"], l["x"]))
