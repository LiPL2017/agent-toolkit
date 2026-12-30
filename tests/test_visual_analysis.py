"""参考图风格方案集成测试，无需联网或生成素材。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/studio-orchestrator/scripts"))
import contract
import state_machine
import visual_analysis as visual
sys.path.pop(0)

KEY = "visual_profile_sky"
SKILL = ROOT / "skills/visual-art-analyst"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class VisualTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.profile = read(SKILL / "references/example.json")
        self.refs = [{"id": k, "path": f"refs/{k}.png"} for k in self.profile["sources"]]
        self.unit = dict(id="shot", status="generated", stage_id="keyframe_production",
                         dependencies=dict(global_sections=[KEY], references=["palace", "mountain"]))
        contract.init_project(self.path, "测试", "film-commercial")

    def commit(self, scope, changes):
        rev = read(self.path / "project.json")["project_revision"]
        contract.commit_proposal(self.path, dict(scope=scope, changes=changes,
                                                  base_project_revision=rev))

    def bind(self):
        self.commit("bible", {"global_sections." + KEY: self.profile, "reference_assets": self.refs})
        bible = read(self.path / "assets_bible.json")
        digest = contract.compute_dependency_hash(self.path, {}, bible, self.unit)
        self.unit["lineage"] = {"dependency_hash_used": digest}
        self.commit("project", {"units": [self.unit]})

    def test_domains_and_legacy(self):
        for name in ("film-commercial", "film-narrative", "game-asset-3d"):
            path = self.path / name
            contract.init_project(path, "测试", name)
            self.assertEqual(contract.validate_project(path), [])
            for stage in contract.load_domain(name)["stages"][:2]:
                self.assertIn("visual-art-analyst", stage["skills"])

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

    def test_review(self):
        self.bind()
        report = {"passed": True}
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
        unit = state_machine.apply_critic_result(self.path, "shot", {}, critic_enabled=False)
        self.assertEqual(unit["status"], "awaiting_human")
