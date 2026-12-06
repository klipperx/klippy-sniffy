import os
import re
import shutil
import subprocess
import tempfile
import unittest

HTML_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy", "index.html"
)


class FrontendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(HTML_PATH, encoding="utf-8") as f:
            cls.html = f.read()

    def test_all_decoders_have_questions_and_explanations(self):
        for kind in ("fm", "dab", "adsb", "sensors", "tv"):
            self.assertRegex(self.html, r'DECODE_QS\s*=\s*\{[^}]*\b%s\s*:' % kind)
            self.assertRegex(self.html, r'EXPLAIN\s*=\s*\{[^}]*\b%s\s*:' % kind)
        self.assertRegex(self.html, r'STOP_DECODER\s*=\s*\{[^}]*\btv\s*:\s*"tv"')

    def test_no_window_history_shadowing(self):
        self.assertIsNone(re.search(r'\bconst\s+history\b', self.html))
        self.assertIn("viewHistory", self.html)

    def test_js_syntax_if_node_available(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        m = re.search(r"<script>\s*(.*?)\s*</script>", self.html, re.S)
        self.assertIsNotNone(m)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
            tf.write(m.group(1))
            path = tf.name
        try:
            res = subprocess.run([node, "--check", path], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
