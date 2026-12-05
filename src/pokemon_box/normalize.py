import re
import unicodedata


def normalize_name(name: str) -> str:
    """Normalize Unicode, case and whitespace; preserve meaningful punctuation."""
    value = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"\s+", " ", value).strip()

