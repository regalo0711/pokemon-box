"""起動用GAS（gas/launcher.gs）の純粋な関数を macOS の JavaScript で試験する."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "gas" / "launcher.gs").read_text(encoding="utf-8")


class LauncherTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("osascript"), "osascript (macOS) only")
    def test_slots_resale_and_deadline(self):
        checks = (ROOT / "tests" / "gas_launcher_checks.js").read_text(encoding="utf-8")
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as handle:
            handle.write(SOURCE + "\n" + checks)
            handle.flush()
            out = subprocess.run(["osascript", "-l", "JavaScript", handle.name],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip() or out.stderr.strip(), "OK")

    def test_the_token_never_reaches_a_cell_or_log(self):
        self.assertIn("getProperty('GITHUB_TOKEN')", SOURCE)
        import re
        for call in re.findall(r"(?:console\.log|setValue)\(([^;]*)\);", SOURCE):
            code = re.sub(r"'[^']*'", "''", call)  # string literals are fixed text
            self.assertNotRegex(code, r"\btoken\b", call)
        self.assertEqual(SOURCE.count("newTrigger("), 1)  # one trigger only
        self.assertNotIn("everyMinutes(1)", SOURCE)


class AppAuthTests(unittest.TestCase):
    """GitHub App 認証の純粋な関数（PKCS#1→PKCS#8、JWT の中身、秘密を出さないこと）."""

    def run_js(self, code):
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as handle:
            handle.write(SOURCE + "\n" + code)
            handle.flush()
            out = subprocess.run(["osascript", "-l", "JavaScript", handle.name],
                                 capture_output=True, text=True, timeout=60)
        return out.stdout.strip() or out.stderr.strip()

    @unittest.skipUnless(shutil.which("osascript") and shutil.which("openssl"), "macOS + openssl only")
    def test_pkcs1_key_is_wrapped_exactly_like_openssl(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:  # 使い捨ての試験鍵（どこにも登録しない）
            pkcs1 = Path(tmp) / "k1.pem"
            subprocess.run(["openssl", "genrsa", "-out", str(pkcs1), "2048"],
                           check=True, capture_output=True)
            if "BEGIN RSA PRIVATE KEY" not in pkcs1.read_text():  # OpenSSL 3 は PKCS#8 で出す
                subprocess.run(["openssl", "rsa", "-traditional", "-in", str(pkcs1), "-out", str(pkcs1)],
                               check=True, capture_output=True)
            want = subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-in", str(pkcs1)],
                                  check=True, capture_output=True, text=True).stdout
            text = pkcs1.read_text()
        self.assertIn("BEGIN RSA PRIVATE KEY", text)
        flat = text.replace("\n", " ")  # プロパティ画面で改行が空白になった場合
        # 2026-12-21 実際に起きた形：「-----BEGIN/END …-----」の行が欠け、改行が空白になった本文だけ
        bare = " ".join(line for line in text.splitlines() if "-----" not in line)
        bare8 = " ".join(line for line in want.splitlines() if "-----" not in line)
        got = self.run_js(
            "var a = toPkcs8Pem(%s), b = toPkcs8Pem(%s), c = toPkcs8Pem(a),"
            " d = toPkcs8Pem(%s), e = toPkcs8Pem(%s);"
            "JSON.stringify([a, b, c, d, e]);"
            % (json.dumps(text), json.dumps(flat), json.dumps(bare), json.dumps(bare8)))
        self.assertEqual(json.loads(got), [want] * 5)  # 既に PKCS#8 ならそのまま

    @unittest.skipUnless(shutil.which("osascript"), "osascript (macOS) only")
    def test_jwt_claims_and_bad_keys(self):
        got = self.run_js(
            "var c = appJwtClaims(new Date(Date.UTC(2026, 11, 21, 6, 0, 0)), 123456);"
            "var bad = [];"
            "['', 'hello', '-----BEGIN RSA PRIVATE KEY-----\\nAAAA\\n-----END RSA PRIVATE KEY-----', 'MIIBあ']"
            ".forEach(function (k) { try { toPkcs8Pem(k); bad.push('accepted'); } catch (e) { bad.push('rejected'); } });"
            "JSON.stringify([c, bad, b64Url('a+b/c==')]);")
        import json
        claims, bad, url = json.loads(got)
        self.assertEqual(claims, {"iat": 1797832740, "exp": 1797833340, "iss": "123456"})
        self.assertEqual(bad, ["rejected"] * 4)
        self.assertEqual(url, "a-b_c")

    def test_secrets_never_reach_a_log_cell_or_property_dump(self):
        import re
        for call in re.findall(r"console\.log\(([^;]*)\);", SOURCE):
            code = re.sub(r"'[^']*'", "''", call)
            self.assertNotRegex(code, r"\b(token|key|jwt|pat|signature)\b", call)
            self.assertNotRegex(code, r"\.token\b", call)
        self.assertNotIn("getProperties()", SOURCE)  # 全プロパティの一括取得・表示をしない
        self.assertIn("GITHUB_TOKEN", SOURCE)  # PAT は移行検証が終わるまで予備として残す
