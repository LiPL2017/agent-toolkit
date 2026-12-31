"""参考图风格方案集成测试，无需联网或生成素材。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/studio-orchestrator/scripts"))
import adapter_loader
import contract
import state_machine
import visual_analysis as visual
sys.path.pop(0)

KEY = "visual_profile_sky"
SKILL = ROOT / "skills/visual-art-analyst"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class VisualTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.profile = read(SKILL / "references/example.json")
        self.refs = [{"id": k, "path": f"refs/{k}.png"} for k in self.profile["sources"]]
        self.unit = dict(
            id="shot",
            status="generated", current_revision=1,
            stage_id="keyframe_production",
            dependencies=dict(global_sections=[KEY], references=["palace", "mountain"]),
            spec_pro=dict(capability="image_generation", prompt="sky palace"),
        )
        contract.init_project(self.path, "测试", "film-commercial")

    def commit(self, scope, changes):
        rev = read(self.path / "project.json")["project_revision"]
        contract.commit_proposal(self.path, dict(scope=scope, changes=changes,
                                                  base_project_revision=rev))

    def bind(self):
        self.commit("bible", {"global_sections." + KEY: self.profile, "reference_assets": self.refs})
        bible = read(self.path / "assets_bible.json")
        digest = contract.compute_dependency_hash(self.path, {}, bible, self.unit)
        self.unit["lineage"] = {"dependency_hash_used": digest, "last_run_id": "r1"}
        self.commit("project", {"units": [self.unit]})

    def test_domains_stage_bindings(self):
        expected_stages = {
            "film-commercial": ("intake", "plan", "keyframe_production"),
            "film-narrative": ("intake", "plan", "keyframe_production"),
            "game-asset-3d": ("intake", "plan", "concept_art", "turnaround_sheet"),
        }
        for name, stage_ids in expected_stages.items():
            path = self.path / name
            contract.init_project(path, "测试", name)
            self.assertEqual(contract.validate_project(path), [])
            stages = {s["id"]: s for s in contract.load_domain(name)["stages"]}
            for sid in stage_ids:
                self.assertIn("visual-art-analyst", stages[sid]["skills"])

    def test_schema(self):
        schema = read(SKILL / "schemas/visual-analysis.schema.json")
        self.assertEqual(schema["properties"]["sources"]["additionalProperties"]["required"], visual.CORE)
        self.assertEqual(len(set(visual.CORE + visual.OPTIONAL)), 23)

    def test_invalid_sources_atomic(self):
        before = read(self.path / "assets_bible.json")
        self.profile["rules"]["color"]["source"] = "missing"
        with self.assertRaises(contract.ContractError):
            self.bind()
        self.assertEqual(before, read(self.path / "assets_bible.json"))

    def test_missing_reference_dependency(self):
        self.unit["dependencies"]["references"].pop()
        with self.assertRaises(contract.ContractError):
            self.bind()

    def test_validate_project_handles_malformed_units_and_profile(self):
        proj = read(self.path / "project.json")
        proj["units"] = 123
        write(self.path / "project.json", proj)
        errors = contract.validate_project(self.path)
        self.assertTrue(any("units" in err for err in errors))

        proj["units"] = []
        write(self.path / "project.json", proj)
        bible = read(self.path / "assets_bible.json")
        bible["global_sections"][KEY] = {"version": "2"}
        write(self.path / "assets_bible.json", bible)
        errors = contract.validate_project(self.path)
        self.assertTrue(any(KEY in err for err in errors))

    def test_malformed_global_sections_duplicate_and_no_legacy_deps(self):
        self.assertEqual(visual.selected({"deps": {"global_sections": [KEY]}}), [])

        self.unit["dependencies"]["global_sections"] = KEY
        with self.assertRaises(contract.ContractError):
            self.bind()

        self.unit["dependencies"]["global_sections"] = [KEY, KEY]
        self.bind()
        self.assertEqual(visual.selected(self.unit), [KEY])

        self.commit("bible", {"global_sections.visual_profile_other": self.profile})
        self.unit["dependencies"]["global_sections"] = [KEY, "visual_profile_other"]
        with self.assertRaises(contract.ContractError):
            self.commit("project", {"units": [self.unit]})

    def test_compile_run_validation_and_scoping(self):
        self.unit["status"] = "pending"
        self.bind()

        # 无关场次损坏的视觉方案不应阻塞已正确绑定单元的编译
        bible = read(self.path / "assets_bible.json")
        bible["global_sections"]["visual_profile_unrelated"] = {"version": "bad"}
        write(self.path / "assets_bible.json", bible)
        compiled = adapter_loader.compile_run(self.path, stage_id="keyframe_production")
        self.assertEqual(compiled["status"], "prepared")
        adapter_loader.cancel_run(self.path, compiled["run_id"])

        # 当前单元自身缺少参考图绑定时应拦截编译
        proj = read(self.path / "project.json")
        proj["units"][0]["dependencies"]["references"] = ["palace"]
        write(self.path / "project.json", proj)
        with self.assertRaises(adapter_loader.RunLifecycleError):
            adapter_loader.compile_run(self.path, stage_id="keyframe_production")

    def test_review(self):
        self.bind()
        report = dict(passed=True, unit_id="shot", run_id="r1", artifact_revision=1)
        def apply():
            return state_machine.apply_critic_result(self.path, "shot", report)
        with self.assertRaises(state_machine.StateTransitionError):
            apply()
        report["visual_checks"] = {
            k: dict(matched=False, evidence="未匹配", fix="调整光色或构图")
            for k in self.profile["rules"]}
        with self.assertRaises(state_machine.StateTransitionError):
            apply()
        report["visual_checks"]["color"]["matched"] = True
        # 无关场次损坏的视觉方案不应阻塞健康单元的 Critic 提交
        bible = read(self.path / "assets_bible.json")
        bible["global_sections"]["visual_profile_unrelated"] = {"version": "bad"}
        write(self.path / "assets_bible.json", bible)
        self.assertEqual(apply()["status"], "critic_passed")

    def test_hash_scope(self):
        self.bind()
        bible = read(self.path / "assets_bible.json")
        def hashes():
            return [contract.compute_dependency_hash(self.path, {}, bible, u)
                    for u in (self.unit, {"id": "other"})]
        a, b = hashes()
        bible["global_sections"][KEY]["rules"]["color"]["instruction"] = "冷灰"
        c, d = hashes()
        self.assertNotEqual(a, c)
        self.assertEqual(b, d)

    def test_stale_on_rule_change(self):
        self.bind()
        self.commit("bible", {"global_sections." + KEY + ".rules.color.instruction": "冷灰"})
        self.assertEqual(read(self.path / "project.json")["units"][0]["status"], "stale")

    def test_disabled_review(self):
        self.bind()
        unit = state_machine.apply_critic_result(self.path, "shot", dict(unit_id="shot", run_id="r1", artifact_revision=1), critic_enabled=False)
        self.assertEqual(unit["status"], "awaiting_human")

    def test_late_report_cannot_update_new_publication(self):
        self.bind()
        old = dict(unit_id="shot", run_id="r1", artifact_revision=1, passed=False)
        project = read(self.path / "project.json")
        unit = project["units"][0]
        unit.update(current_revision=2, lineage={"last_run_id": "r2"})
        write(self.path / "project.json", project)
        for report in (old, {}, dict(old, run_id="r2"), dict(old, artifact_revision=2),
                       dict(old, run_id="r2", artifact_revision=2, unit_id="other")):
            for enabled in (True, False):
                with self.assertRaisesRegex(state_machine.StateTransitionError, "artifact_revision"):
                    state_machine.apply_critic_result(self.path, "shot", report, critic_enabled=enabled)
                self.assertEqual(read(self.path / "project.json"), project)
