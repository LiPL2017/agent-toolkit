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

    def report(self, *args):
        source = self.root / "analysis.json"
        source.write_text(json.dumps(self.data), encoding="utf-8")
        return self.run_script("generate_report.py", source, self.out, *args)

    def test_levels(self):
        stats = json.loads(self.run_script("analyze_image.py").stdout)
        self.assertEqual(stats["dark_mid_light"], [75, 0, 25])
        self.assertEqual(stats["palette"][0], ["#000000", 75])

    def test_phone_screenshot(self):
        im = Image.new("RGB", (500, 2500), "black")
        im.paste("#303030", (0, 1550, 500, 2500))
        im.paste("#eeeeee", (0, 950, 500, 1550))
        im.save(self.pic)
        whole = json.loads(self.run_script("analyze_image.py").stdout)
        self.assertNotIn("crop", whole)
        self.assertAlmostEqual(whole["dark_mid_light"][0], 76, delta=0.5)
        args = ("--crop", "0", "950", "500", "1550")
        stats = json.loads(self.run_script("analyze_image.py", *args).stdout)
        self.assertEqual(stats["crop"], [0, 950, 500, 1550])
        self.assertEqual(stats["dark_mid_light"], [0, 0, 100])
        self.assertEqual(stats["palette"], [["#EEEEEE", 100]])
        self.assertEqual(self.report().returncode, 0)
        original = self.out.read_text(encoding="utf-8")
        self.out.unlink()
        self.assertEqual(self.report(*args).returncode, 0)
        html = self.out.read_text(encoding="utf-8")
        for token in ("[0, 950, 500, 1550]", "0.0% / 0.0% / 100.0%", "left:25%;top:50%"):
            self.assertIn(token, html)
        def preview(page):
            return page.split("base64,")[1].split('"')[0]
        self.assertEqual(preview(html), preview(original))

    def test_invalid_crop(self):
        for box in [(-1, 0, 5, 5), (1, 0, 1, 5), (0, 3, 8, 2), (0, 0, 101, 50)]:
            with self.subTest(box=box):
                result = self.report("--crop", *map(str, box))
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.out.exists())

    def test_offline(self):
        before = self.pic.read_bytes()
        result = self.report()
        self.assertEqual(result.returncode, 0, result.stderr)
        html = self.out.read_text(encoding="utf-8")
        for token in ["&lt;script&gt;", "data:image/png;base64,", 'for="f3"', "灰度"]:
            self.assertIn(token, html)
        for token in ["<script>", "复现提示词", "https://", str(self.pic)]:
            self.assertNotIn(token, html)
        self.assertNotEqual(self.report().returncode, 0)
        self.assertEqual(before, self.pic.read_bytes())
        self.assertEqual(len(list(self.root.iterdir())), 3)

    def test_interactive_panels(self):
        self.data["questions"] = ["光从哪来？"]
        self.data["prompt"] = "海边 <远景>"
        del self.data["findings"][1]["point"]
        self.assertEqual(self.report().returncode, 0)
        html = self.out.read_text(encoding="utf-8")
        for key in ("overview", "f1", "f2", "f3", "experiment", "questions", "prompt", "colors"):
            self.assertEqual(html.count(f'id="panel-{key}"'), 1)
            self.assertIn(f'#{key}:checked ~ section #panel-{key}', html)
            self.assertIn(f'<label for="{key}">', html)
        self.assertIn('aria-controls="panel-overview" checked', html)
        self.assertNotIn('for="f2" title=', html)
        self.assertIn('海边 &lt;远景&gt;', html)

    def test_invalid(self):
        for point in [[True, 20], [101, 10], ["10", 5], [50]]:
            self.data["findings"][0]["point"] = point
            self.assertIn("ValueError", self.report().stderr)
            self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
