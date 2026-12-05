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
    "tape uncut": "unopened",
    "テープカット": "tape_cut", "tape cut": "tape_cut",
    "開封済み": "opened", "opened": "opened",
}


def normalize_condition(raw_condition: str):
    """Map only explicit known labels; ambiguous text stays unknown."""
    from .models import Condition

    return Condition(_CONDITION_ALIASES.get(normalize_name(raw_condition), "unknown"))

