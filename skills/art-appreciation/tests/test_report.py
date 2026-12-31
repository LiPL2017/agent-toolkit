import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pic = self.root / "图 片.png"
        im = Image.new("RGBA", (100, 50))
        im.paste("black", (0, 0, 75, 50))
        im.save(self.pic)
        self.out = self.root / "报告.html"
        self.data = dict(title="<script>alert(1)</script>", summary="黑白", experiment="反转",
                         findings=[dict(topic=t, observation="左黑", effect="聚焦",
                                        practice="留白", point=[25, 50]) for t in "甲乙丙"])

    def run_script(self, name, *args):
        return subprocess.run([sys.executable, "-B", SCRIPTS / name, self.pic, *args],
                              cwd=self.root, capture_output=True, text=True)

    def report(self):
        source = self.root / "analysis.json"
        source.write_text(json.dumps(self.data), encoding="utf-8")
        return self.run_script("generate_report.py", source, self.out)

    def test_levels(self):
        stats = json.loads(self.run_script("analyze_image.py").stdout)
        self.assertEqual(stats["dark_mid_light"], [75, 0, 25])
        self.assertEqual(stats["palette"][0], ["#000000", 75])

    def test_offline(self):
        before = self.pic.read_bytes()
        result = self.report()
        self.assertEqual(result.returncode, 0, result.stderr)
        html = self.out.read_text(encoding="utf-8")
        for token in ["&lt;script&gt;", "data:image/png;base64,", 'href="#f3"', "灰度"]:
            self.assertIn(token, html)
        for token in ["<script>", "复现提示词", "https://", str(self.pic)]:
            self.assertNotIn(token, html)
        self.assertNotEqual(self.report().returncode, 0)
        self.assertEqual(before, self.pic.read_bytes())
        self.assertEqual(len(list(self.root.iterdir())), 3)

    def test_invalid(self):
        for point in [[True, 20], [101, 10], ["10", 5], [50]]:
            self.data["findings"][0]["point"] = point
            self.assertIn("ValueError", self.report().stderr)
            self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
