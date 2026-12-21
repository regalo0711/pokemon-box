"""起動用GAS（gas/launcher.gs）のスクリプトプロパティが手順書に載っているかの試験。

launcher.gs の getProperty / setProperty / deleteProperty に渡すプロパティ名を集め、
docs/launch_and_resale_operations.md にすべて書かれていることを確かめる。
あわせて、手順書に秘密鍵やトークンらしき文字列が無いことを確かめる。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "gas" / "launcher.gs"
DOC = ROOT / "docs" / "launch_and_resale_operations.md"

PROP_CALL = re.compile(r"""\.(?:get|set|delete)Property\(\s*['"]([A-Za-z0-9_]+)['"]""")

# 手順書に載せなくてよい内部用の記録（現状はすべて手順書に載っているので空）。
INTERNAL_ALLOWLIST: frozenset = frozenset()


def launcher_property_names(source: str) -> set:
    return set(PROP_CALL.findall(source))


def missing_from_doc(names, doc: str) -> list:
    """手順書に単語として現れない名前（TEST_SPREADSHEET_ID が SPREADSHEET_ID の代わりにならないよう境界を見る）。"""
    missing = []
    for name in sorted(names):
        if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", doc):
            missing.append(name)
    return missing


class LauncherDocPropsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = LAUNCHER.read_text(encoding="utf-8")
        cls.doc = DOC.read_text(encoding="utf-8")

    def test_collects_known_properties(self):
        names = launcher_property_names(self.source)
        # 正規表現が壊れて何も拾わなくなった場合に気付けるよう、主要な名前を確認する。
        for expected in ("SPREADSHEET_ID", "ENABLED", "GITHUB_TOKEN",
                         "GH_APP_ID", "GH_APP_PRIVATE_KEY", "GH_APP_INSTALLATION_ID"):
            self.assertIn(expected, names)

    def test_all_properties_documented(self):
        names = launcher_property_names(self.source) - INTERNAL_ALLOWLIST
        missing = missing_from_doc(names, self.doc)
        self.assertEqual(missing, [], "手順書に載っていないスクリプトプロパティ: %s" % missing)

    def test_detects_missing_name(self):
        # 名前が1つ消えた手順書では検出されること（試験自体の確認）。
        names = launcher_property_names(self.source) - INTERNAL_ALLOWLIST
        target = "TEST_SPREADSHEET_ID"
        self.assertIn(target, names)
        broken = self.doc.replace(target, "")
        self.assertEqual(missing_from_doc(names, broken), [target])

    def test_doc_has_no_secrets(self):
        self.assertIsNone(re.search(r"BEGIN[A-Z ]*PRIVATE KEY", self.doc), "秘密鍵の目印がある")
        self.assertNotIn("ghp_", self.doc, "ghp_ で始まる文字列がある")
        self.assertNotIn("github_pat_", self.doc, "github_pat_ で始まる文字列がある")


if __name__ == "__main__":
    unittest.main()
