"""实际解码与质检证据回归。"""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/media-quality-review/scripts/inspect_media.py"
sys.path.insert(0, str(ROOT / "skills/studio-orchestrator/scripts"))
import quality_checks


@pytest.mark.parametrize("domain", ["film-commercial", "film-narrative"])
def test_video_evidence(domain):
    stages = json.loads((ROOT / "domains" / domain / "domain.json").read_text(encoding="utf8"))["stages"]
    for stage in stages[-2:]:
        config = stage["critic"]
        assert config["enabled"] and config["max_auto_retries"] == 0
        report = {"passed": True, "checks": {}}
        with pytest.raises(ValueError):
            quality_checks.validate_report({}, report, config, None)
        for rule in config["rules"]:
            report["checks"][rule] = {"matched": True, "evidence": "0.3s 手表轮廓清楚"}
        quality_checks.validate_report({}, report, config, None)
        report["checks"][rule]["matched"] = False
        with pytest.raises(ValueError):
            quality_checks.validate_report({}, report, config, None)


@pytest.mark.skipif(not all(map(shutil.which, ["ffmpeg", "ffprobe"])), reason="未安装媒体工具")
def test_actual_media(tmp_path):
    def generate(name, source):
        path = tmp_path / name
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-threads", "1",
                        str(path)], check=True)
        return path

    png = generate("透明.png", "color=black@0:s=32x32:r=1:d=1,format=rgba")
    data = json.loads(subprocess.check_output([sys.executable, SCRIPT, png]))
    assert data["samples"][0]["transparent_fraction"] == 1
    video = generate("motion.mp4", "testsrc2=s=64x64:r=10:d=1")
    data = json.loads(subprocess.check_output([sys.executable, SCRIPT, video, "--video"]))
    assert data["width"] == 64 and not data["audio"]
    assert len(data["samples"]) == 5 and data["samples"][-1]["mean_luma_change"] > 0
    video.write_bytes(b"invalid")
    assert subprocess.run([sys.executable, SCRIPT, video, "--video"]).returncode != 0


def test_paired_benchmark():
    import runpy
    summarize = runpy.run_path(str(ROOT / "evals/compare.py"))["summarize"]
    rows = [dict(case=f"A{i}", version=v, passed=1, first_pass=int(i <= 4),
                 reworks=int(i > 4), cost=i, seconds=1)
            for i in range(1, 9) for v in ("old", "new")]
    assert summarize(rows)["new"]["first_pass"] == 0.5
    for invalid in (rows[:-1], rows + rows[:1]):
        with pytest.raises(ValueError):
            summarize(invalid)
