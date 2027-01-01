"""场景定帧、风格迁移与换机位的离线集成测试。"""
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/studio-orchestrator/scripts"))
import adapter_loader as loader
import contract
import visual_analysis
sys.path.pop(0)


class SceneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        contract.init_project(self.root, "天宫", "film-narrative")
        self.project = self.root / "project.json"
        self.bible = self.root / "assets_bible.json"
        data = json.loads(self.bible.read_text(encoding="utf-8"))
        profile = json.loads((ROOT / "skills/visual-art-analyst/references/example.json")
                             .read_text(encoding="utf-8"))
        for key in ("lighting", "material"):
            profile["rules"][key] = dict(profile["rules"]["color"], instruction=key + " cue")
        data["global_sections"]["visual_profile_sky"] = profile
        data["reference_assets"] = [{"id": k, "path": f"refs/{k}.png"} for k in profile["sources"]]
        for asset in data["reference_assets"]:
            (self.root / asset["path"]).write_bytes(asset["id"].encode())
        self.bible.write_text(json.dumps(data), encoding="utf-8")
        self.data = json.loads(self.project.read_text(encoding="utf-8"))
        self.path = self.root / "outputs/frame.png"
        self.path.write_bytes(b"frame")
        deps = dict(global_sections=["visual_profile_sky"], references=list(profile["sources"]))
        self.frame = dict(id="sky", stage_id="keyframe_production", status="locked",
                          current_revision=1, dependencies=deps,
                          spec_pro=dict(capability="scene_frame", prompt="sky palace",
                                        scene_task=dict(kind="frame")),
                          artifacts=[dict(id="primary", path="outputs/frame.png",
                                          sha256=contract.compute_file_sha256(self.path))])
        self.shot = dict(id="shot", stage_id="keyframe_production", status="pending",
                         dependencies=deps, depends_on=[dict(unit_id="sky", artifact_id="primary")],
                         spec_pro=dict(capability="scene_variation", prompt="look down",
                                       scene_task=dict(kind="derive", frame="sky",
                                                       references=dict(layout="mountain", style="palace"))))
        self.data["units"] = [self.frame, self.shot]
        self.frame["lineage"] = dict(dependency_hash_used=contract.compute_dependency_hash(
            self.root, self.data, data, self.frame))

    def compile(self, uid="shot"):
        self.project.write_text(json.dumps(self.data), encoding="utf-8")
        return loader.compile_run(self.root, stage_id="keyframe_production", unit_ids=[uid])

    def job(self, run):
        path = self.root / "work/runs" / run["run_id"] / "host_delegation.json"
        return json.loads(path.read_text(encoding="utf-8"))["jobs"][0]

    def test_frame(self):
        self.frame["status"] = "pending"
        job = self.job(self.compile("sky"))
        self.assertEqual(job["requested_tool"], "GPT Image")
        self.assertEqual(job["reference_inputs"], [])
        self.assertIn("PRESERVE lighting: lighting cue", job["prompt"])

    def test_host(self):
        job = self.job(self.compile())
        self.assertEqual(job["requested_tool"], "Google Gemini Image")
        self.assertEqual(job["reference_inputs"], ["outputs/frame.png", "refs/palace.png", "refs/mountain.png"])
        self.assertIn("Image 2: color", job["prompt"])
        self.assertIn("Image 3: camera", job["prompt"])
        self.assertNotIn("inputs", json.loads(self.project.read_text())["units"][1]["spec_pro"])

    def test_single_reference(self):
        del self.shot["spec_pro"]["scene_task"]["references"]
        self.assertEqual(self.job(self.compile())["reference_inputs"], ["outputs/frame.png"])

    def test_google_request(self):
        self.data["engine_profiles"]["scene_variation"].update(execution_mode="http_api", model="test")
        self.shot["spec_pro"]["scene_task"]["kind"] = "transfer"
        run = self.compile()
        adapter = loader.load_adapter("direct_model")
        with patch.dict(os.environ, GEMINI_API_KEY="offline"), patch.object(
                adapter, "_dispatch_and_decode", return_value=("failed", 400, None, None, "offline")) as send:
            adapter.execute_batch(self.root, self.root / "work/runs" / run["run_id"], run)
        parts = json.loads(send.call_args.kwargs["req"].data)["contents"][0]["parts"]
        self.assertEqual([base64.b64decode(p["inlineData"]["data"]) for p in parts[:-1]],
                         [b"frame", b"palace", b"mountain"])
        self.assertIn("Transfer", parts[-1]["text"])

    def test_reject_changed_frame_before_authorization(self):
        run = self.compile()
        self.path.write_bytes(b"changed")
        with self.assertRaisesRegex(loader.RunLifecycleError, "锁定版本"):
            loader.execute_run(self.root, run["run_id"])

    def test_reject_unlocked_or_chained(self):
        self.frame["status"] = "rework"
        with self.assertRaisesRegex(loader.RunLifecycleError, "已锁定"):
            self.compile()
        self.frame["status"] = "locked"
        self.frame["spec_pro"]["scene_task"] = dict(kind="derive")
        with self.assertRaises(loader.RunLifecycleError):
            self.compile()

    def test_missing_binding(self):
        self.shot["depends_on"] = []
        with self.assertRaisesRegex(loader.RunLifecycleError, "depends_on"):
            self.compile()

    def test_missing_style(self):
        self.shot["spec_pro"]["scene_task"] = dict(kind="transfer", frame="sky")
        with self.assertRaisesRegex(loader.RunLifecycleError, "风格原图"):
            self.compile()

    def test_drift(self):
        profile = json.loads(self.bible.read_text())["global_sections"]["visual_profile_sky"]
        checks = {k: dict(matched=True, evidence="与定帧一致") for k in profile["rules"]}
        checks["lighting"] = dict(matched=False, evidence="逆光消失", fix="恢复轮廓光")
        with self.assertRaisesRegex(ValueError, "lighting"):
            visual_analysis.validate_review(profile, dict(passed=True, visual_checks=checks))

    def test_shot_review(self):
        bible = json.loads(self.bible.read_text(encoding="utf-8"))
        rules = bible["global_sections"]["visual_profile_sky"]["rules"]
        report = dict(passed=True, visual_checks={
            k: dict(matched=True, evidence="与定帧一致") for k in rules})
        with self.assertRaisesRegex(ValueError, "定帧对照"):
            visual_analysis.validate_bound_report(bible, self.shot, report)
        report["scene_checks"] = dict(identity=dict(matched=True, evidence="盘龙柱保留"),
                                      shot=dict(matched=False, evidence="仍为仰拍", fix="改俯拍"))
        with self.assertRaisesRegex(ValueError, "shot"):
            visual_analysis.validate_bound_report(bible, self.shot, report)
        report["passed"] = False
        visual_analysis.validate_bound_report(bible, self.shot, report)

    def test_brand_overlay(self):
        bible = json.loads(self.bible.read_text(encoding="utf-8"))
        bible["reference_assets"][0]["role"] = "brand_overlay"
        self.bible.write_text(json.dumps(bible), encoding="utf-8")
        with self.assertRaisesRegex(loader.RunLifecycleError, "品牌"):
            self.compile()

    def test_rework_after_compile(self):
        run = self.compile()
        data = json.loads(self.project.read_text(encoding="utf-8"))
        data["units"][0]["status"] = "rework"
        self.project.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(loader.RunLifecycleError, "已锁定"):
            loader.execute_run(self.root, run["run_id"])
