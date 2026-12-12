import re
import unicodedata


def normalize_name(name: str) -> str:
    """Normalize Unicode, case and whitespace; preserve meaningful punctuation."""
    value = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"\s+", " ", value).strip()


_CONDITION_ALIASES = {
    "シュリンクあり": "sealed", "シュリンク付き": "sealed", "sealed": "sealed",
    "シュリンクなし": "unsealed", "unsealed": "unsealed",
    "未開封": "unopened", "unopened": "unopened",
    "未開封(テープ未カット)": "unopened",
    "未開封(テープ未切断)": "unopened",
    "テープ未カット": "unopened", "テープ未切断": "unopened",
    # The store states the box tape is still on (ホムラ「未開封BOX/テープ付」, マサイ「テープ付き」).
    "テープ付": "unopened", "テープ付き": "unopened",
    "tape uncut": "unopened",
    "テープカット": "tape_cut", "tape cut": "tape_cut",
    "開封済み": "opened", "opened": "opened",
}


def normalize_condition(raw_condition: str):
    """Map only explicit known labels; ambiguous text stays unknown."""
    from .models import Condition

    return Condition(_CONDITION_ALIASES.get(normalize_name(raw_condition), "unknown"))



_SERIES_WORDS = (
    "ポケモンカードゲーム", "ポケカ", "スカーレット&バイオレット", "スカーレットバイオレット",
    "ソード&シールド", "ソードシールド", "サン&ムーン", "サンムーン",
    "強化拡張パック", "拡張パック", "ハイクラスパック", "box", "ボックス",
)


_KEEP_IN_BRACKETS = re.compile(r"dx|カートン|ケース|セット|パック|\d+\s*box|box\s*\d")


def match_key(name: str) -> str:
    """Looser key for matching another store's title to a master name.

    Removes only decoration that never distinguishes two BOX products:
    bracketed series codes/category tags, series and pack-type words, quotes,
    spaces and punctuation.  デラックス/DX, ex, V, GX, 151 and every other word
    stay, so a regular BOX never matches its DX edition.  Callers must treat a
    key that fits more than one product as unmatched.
    """
    value = normalize_name(name).replace("デラックス", "dx")
    # Quote marks only delimit the title; text around them (DX, カートン...)
    # is kept and filtered by the same word rules as the rest.
    value = value.replace("「", " ").replace("」", " ")
    # Bracketed codes/tags are dropped, except brackets that name an edition
    # or a different unit (DX, carton, case, set, pack): those stay.
    value = re.sub(r"[\[\(【\{<（]([^\]\)】\}>）]*)[\]\)】\}>）]",
                   lambda m: f" {m.group(1)} " if _KEEP_IN_BRACKETS.search(m.group(1)) else " ",
                   value)
    value = value.replace("＆", "&")
    for word in sorted(_SERIES_WORDS, key=len, reverse=True):
        value = value.replace(word, " ")
    value = re.sub(r"^(?:mega\s+)+(?=\S)", "", value.strip())
    value = value.replace("pokémon", "ポケモン").replace("pokemon", "ポケモン")
    value = re.sub(r"[\s・･\-‐―!！?？、。,.&'\"「」『』]+", "", value)
    if "dx" in value:  # edition marker in any position -> one trailing "dx"
        value = value.replace("dx", "") + "dx"
    return value


# A match key made only of a set ordinal (第1弾, 第2弾 ...) names no product
# by itself: 旧裏, ADV, e and ジム all have a 「第1弾」.  Such names are
# matched exactly (normalize_name) and never by key.
_GENERIC_KEY = re.compile(r"(?:第\d+弾)?")


def loose_match_key(name: str) -> str:
    """``match_key`` for loose matching, or "" when the key is too generic.

    Empty keys (names made only of series/pack words, e.g. サン&ムーン) and
    ordinal-only keys (第1弾 拡張パック -> 第1弾) are exact-match only."""
    key = match_key(name)
    return "" if _GENERIC_KEY.fullmatch(key) else key
