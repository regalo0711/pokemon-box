"""画像の読み込み・ハッシュ・色領域・格子の検出（OpenCV）。固定座標に依存しない共通処理。"""
import hashlib
from pathlib import Path


def _cv():
    import cv2  # noqa: PLC0415 - 任意の依存
    import numpy as np  # noqa: PLC0415
    return cv2, np


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load(path):
    cv2, _ = _cv()
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"画像を読み込めません: {Path(path).name}")
    return image


def dhash(image, size: int = 16) -> str:
    """知覚ハッシュ（再圧縮・縮小された同じ画像の検出用）。"""
    cv2, np = _cv()
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, (size + 1, size), interpolation=cv2.INTER_AREA)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    return "".join("1" if b else "0" for b in bits)


def hamming(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) + abs(len(a) - len(b))


# HSV の色範囲（OpenCV: H 0-179）。店舗ごとに上書きできる。
COLOR_RANGES = {
    "yellow": [((18, 90, 140), (38, 255, 255))],
    "red": [((0, 110, 110), (8, 255, 255)), ((170, 110, 110), (179, 255, 255))],
}


def color_mask(image, name: str, ranges=None):
    cv2, np = _cv()
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = None
    for lo, hi in (ranges or COLOR_RANGES)[name]:
        part = cv2.inRange(hsv, np.array(lo), np.array(hi))
        mask = part if mask is None else cv2.bitwise_or(mask, part)
    return mask


def regions(mask, *, min_area_ratio: float = 0.0008, max_area_ratio: float = 0.2,
            close: int = 5) -> list[tuple[int, int, int, int]]:
    """マスクの連結領域の外接矩形 (x, y, w, h)。画像サイズに対する比率で大きさを絞る。"""
    cv2, np = _cv()
    if close:
        kernel = np.ones((close, close), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    total = mask.shape[0] * mask.shape[1]
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    boxes = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if min_area_ratio * total <= w * h <= max_area_ratio * total:
            boxes.append((int(x), int(y), int(w), int(h)))
    return boxes


def cluster_1d(values: list[float], tolerance: float) -> list[float]:
    """近い値をまとめた中心の一覧（行・列の推定用）。"""
    centers: list[list[float]] = []
    for v in sorted(values):
        if centers and abs(v - sum(centers[-1]) / len(centers[-1])) <= tolerance:
            centers[-1].append(v)
        else:
            centers.append([v])
    return [sum(c) / len(c) for c in centers]


def grid_positions(boxes, image_shape) -> list[tuple[int, int, tuple]]:
    """矩形を行・列に割り当てる（行数・列数は画像から推定し、固定しない）。"""
    if not boxes:
        return []
    h, w = image_shape[:2]
    rows = cluster_1d([y + bh / 2 for _, y, _, bh in boxes], h * 0.04)
    cols = cluster_1d([x + bw / 2 for x, _, bw, _ in boxes], w * 0.03)
    out = []
    for b in boxes:
        cy, cx = b[1] + b[3] / 2, b[0] + b[2] / 2
        r = min(range(len(rows)), key=lambda i: abs(rows[i] - cy))
        c = min(range(len(cols)), key=lambda i: abs(cols[i] - cx))
        out.append((r + 1, c + 1, b))
    return sorted(out)


def crop(image, box, pad: int = 0):
    x, y, w, h = box
    H, W = image.shape[:2]
    return image[max(0, y - pad):min(H, y + h + pad), max(0, x - pad):min(W, x + w + pad)]


def descriptor(image):
    """商品画像の特徴量（CardManagerOCR の image_matcher と同じ考え方：縮小画像＋HSV＋エッジ）。"""
    cv2, np = _cv()
    img = cv2.resize(image, (96, 128), interpolation=cv2.INTER_AREA)
    gray = cv2.equalizeHist(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    low = cv2.resize(gray, (24, 32), interpolation=cv2.INTER_AREA).astype(np.float32).reshape(-1) / 255.0
    low = low - low.mean()
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [18, 8], [0, 180, 0, 256]).reshape(-1)
    hist = hist / max(float(np.linalg.norm(hist)), 1e-9)
    edges = cv2.Canny(gray, 60, 150)
    edge = cv2.resize(edges, (12, 16), interpolation=cv2.INTER_AREA).astype(np.float32).reshape(-1) / 255.0
    vec = np.concatenate([low * 0.6, hist * 2.0, edge * 0.35]).astype(np.float32)
    return vec / max(float(np.linalg.norm(vec)), 1e-9)


def similarity(a, b) -> float:
    _, np = _cv()
    return float(np.dot(a, b))



def split_band(image, mask, box, *, min_width: int, line_ratio: float = 0.85) -> list[tuple[int, int, int, int]]:
    """横に連結した色帯を、区切り線で分ける。区切り線は帯と同じ色相で、帯より暗い・淡い
    画素が縦に連なった列（文字は色相が違うので区切り線と誤らない）。"""
    cv2, np = _cv()
    x, y, w, h = box
    hsv = cv2.cvtColor(image[y:y + h, x:x + w], cv2.COLOR_BGR2HSV).astype(np.int32)
    band = mask[y:y + h, x:x + w] > 0
    hue = int(np.median(hsv[..., 0][band])) if band.any() else 0
    sat = int(np.median(hsv[..., 1][band])) if band.any() else 0
    val = int(np.median(hsv[..., 2][band])) if band.any() else 0
    same_hue = np.abs(hsv[..., 0] - hue) <= 6
    weaker = (hsv[..., 2] < val - 25) | (hsv[..., 1] < sat - 30)
    line = (same_hue & weaker).mean(axis=0) >= line_ratio
    cuts, i = [], 0
    while i < w:                      # 区切り線は細い（太い連なりは文字・模様なので区切りにしない）
        if line[i]:
            j = i
            while j < w and line[j]:
                j += 1
            if j - i <= max(6, w // 150):
                cuts.extend(range(i, j))
            i = j
        else:
            i += 1
    parts, start = [], 0
    for c in cuts + [w]:
        if c - start >= min_width:
            parts.append((x + start, y, c - start, h))
        start = c + 1
    return parts



def longest_runs(mask):
    """各行で、マスクが連続する最長の長さ。"""
    _, np = _cv()
    m = (mask > 0).astype(np.int8)
    out = np.zeros(m.shape[0], dtype=np.int32)
    for y in range(m.shape[0]):
        row = np.concatenate(([0], m[y], [0]))
        d = np.diff(row)
        starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        if len(starts):
            out[y] = int((ends - starts).max())
    return out


def horizontal_bands(mask, *, min_run: float = 0.14, min_height: float = 0.012,
                     col_fill: float = 0.2, min_width: float = 0.08) -> list[tuple[int, int, int, int]]:
    """横長の色帯（価格欄の帯）を行方向の走査で見つける。帯の中は列ごとの充填率で区切る。
    商品画像の同系色は、横に長く続かないので帯にならない。"""
    cv2, np = _cv()
    H, W = mask.shape[:2]
    # 帯の中の文字（別の色）で途切れないよう、横方向にだけ穴埋めしてから走査する
    bridged = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((1, max(3, W // 25)), np.uint8))
    ok = longest_runs(bridged) >= W * min_run
    bands, y = [], 0
    while y < H:
        if ok[y]:
            z = y
            while z < H and (ok[z] or (z + 2 < H and ok[z + 1:z + 3].any())):
                z += 1
            if z - y >= H * min_height:
                bands.append((y, z))
            y = z
        else:
            y += 1
    boxes = []
    for y0, y1 in bands:
        frac = (bridged[y0:y1] > 0).mean(axis=0) >= col_fill
        x = 0
        while x < W:
            if frac[x]:
                e = x
                while e < W and frac[e]:
                    e += 1
                if e - x >= W * min_width:
                    boxes.append((x, y0, e - x, y1 - y0))
                x = e
            else:
                x += 1
    return boxes


def framed_cells(image, *, bright: int = 70, min_size: float = 0.12, edge_cover: float = 0.6,
                 accept=None) -> list[tuple[int, int, int, int]]:
    """細い明るい枠線で囲まれた区画（パネル）。枠線は途切れていてもよい：横線・縦線の位置を
    集約し、4辺の多くに実際の線がある矩形を候補にする（長い線・短い線の2段階）。
    候補のうち accept(矩形) を満たし、他の合格候補を含まない最小のものを区画とする
    （表全体の外枠や、商品写真の枠を区画と誤らない）。"""
    cv2, np = _cv()
    H, W = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY).astype(np.int16)
    local = cv2.blur(gray, (25, 25))
    # 周囲より明るい細線（局所の明るさの差で見る：枠の色が画像ごとに違うため）
    binary = (((gray - local) > 12) | (gray > bright + 60)).astype(np.uint8) * 255
    cands = set()
    for h_ratio, v_ratio in ((0.25, 0.30), (0.15, 0.15)):
        hl = cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((1, int(W * h_ratio)), np.uint8)) > 0
        vl = cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((int(H * v_ratio), 1), np.uint8)) > 0
        ys = [int(y) for y in cluster_1d([float(y) for y in np.where(hl.any(axis=1))[0]], 10)]
        xs = [int(x) for x in cluster_1d([float(x) for x in np.where(vl.any(axis=0))[0]], 10)]
        for i, y0 in enumerate(ys):
            for y1 in ys[i + 1:]:
                if y1 - y0 < H * min_size:
                    continue
                for j, x0 in enumerate(xs):
                    for x1 in xs[j + 1:]:
                        if x1 - x0 < W * min_size:
                            continue
                        top = hl[max(0, y0 - 8):y0 + 9, x0:x1].any(axis=0).mean()
                        bottom = hl[max(0, y1 - 8):y1 + 9, x0:x1].any(axis=0).mean()
                        left = vl[y0:y1, max(0, x0 - 8):x0 + 9].any(axis=1).mean()
                        right = vl[y0:y1, max(0, x1 - 8):x1 + 9].any(axis=1).mean()
                        if min(top, bottom, left, right) >= edge_cover:
                            cands.add((x0, y0, x1 - x0, y1 - y0))
    ok = [c for c in cands if accept is None or accept(c)]

    def inside(a, b):  # a が b の内側（同一は除く）
        return a != b and a[0] >= b[0] - 4 and a[1] >= b[1] - 4 and \
            a[0] + a[2] <= b[0] + b[2] + 4 and a[1] + a[3] <= b[1] + b[3] + 4
    return sorted(c for c in ok if not any(inside(o, c) for o in ok))


def text_bands(mask, *, min_height: int = 6, gap: int = 3) -> list[tuple[int, int]]:
    """文字マスクの行（縦方向の投影で、文字のある行の範囲）。"""
    _, np = _cv()
    rows = (mask > 0).sum(axis=1) > 0
    bands, y, H = [], 0, len(rows)
    while y < H:
        if rows[y]:
            z = y
            while z < H and (rows[z] or rows[z:z + gap].any()):
                z += 1
            if z - y >= min_height:
                bands.append((y, z))
            y = z
        else:
            y += 1
    return bands


def text_lines(mask, *, join: int, min_h: int, max_h: int, min_w: int) -> list[tuple[int, int, int, int]]:
    """1行分の文字列の外接矩形。近い文字をつないだ後、同じ高さ・同じ大きさの塊を、文字の
    高さに比例した隙間までつなぐ（大きな文字の字間にも対応。大きさの違う「状態ラベル」と
    「価格」は別の塊のまま）。"""
    cv2, np = _cv()
    joined = cv2.dilate(mask, np.ones((1, join), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(joined, 8)
    boxes = sorted([int(x), int(y), int(w), int(h)] for x, y, w, h, _ in stats[1:] if h >= min_h * 0.6)
    merged = True
    while merged:
        merged = False
        boxes.sort()
        for i in range(len(boxes)):
            a = boxes[i]
            for j in range(i + 1, len(boxes)):
                b = boxes[j]
                gap = b[0] - (a[0] + a[2])
                if gap > 1.2 * max(a[3], b[3]):
                    break
                overlap = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
                if gap <= 0.7 * max(a[3], b[3]) and overlap >= 0.6 * min(a[3], b[3]) \
                        and max(a[3], b[3]) <= 1.5 * min(a[3], b[3]):
                    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
                    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
                    boxes[i] = [x0, y0, x1 - x0, y1 - y0]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return sorted(tuple(b) for b in boxes if min_h <= b[3] <= max_h and b[2] >= min_w)



_FEATURES: dict = {}


def _orb_features(img, features: int):
    """ORB の特徴点（画像の内容のハッシュでキャッシュ：参照画像を毎回計算し直さない）。"""
    cv2, np = _cv()
    key = (hashlib.blake2b(img.tobytes(), digest_size=16).hexdigest(), img.shape, features)
    if key in _FEATURES:
        return _FEATURES[key]
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    scale = 320 / max(g.shape[:2])
    g = cv2.resize(g, None, fx=scale, fy=scale,
                   interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    kps, des = cv2.ORB_create(features).detectAndCompute(g, None)
    if len(_FEATURES) > 5000:
        _FEATURES.clear()
    _FEATURES[key] = (kps, des)
    return kps, des


def local_match(a, b, *, features: int = 800) -> int:
    """2枚の商品画像の局所特徴（ORB）の一致数のうち、同じ平面上の対応（ホモグラフィ）として
    幾何学的に整合するもの（RANSAC の内点）の数。別の商品なら小さい。"""
    cv2, np = _cv()
    ka, da = _orb_features(a, features)
    kb, db = _orb_features(b, features)
    if da is None or db is None or len(ka) < 8 or len(kb) < 8:
        return 0
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
    good = [m for m, *rest in pairs if rest and m.distance < 0.8 * rest[0].distance]
    if len(good) < 8:
        return 0
    src = np.float32([ka[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([kb[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    _, inliers = cv2.findHomography(src, dst, cv2.RANSAC, 6.0)
    return int(inliers.sum()) if inliers is not None else 0
