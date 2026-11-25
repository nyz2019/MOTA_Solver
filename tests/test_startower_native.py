"""StarTower oracle integrity tests run without Node or the source cache."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets import startower_native


class StarTowerNativeTests(unittest.TestCase):
    def test_staging_rejects_modified_native_code(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            engine = root / "cache/project/src/game/star/engine.js"
            engine.parent.mkdir(parents=True)
            engine.write_bytes(b"modified")
            startower = {"files": [{"path": "project/src/game/star/engine.js", "sha256": "0" * 64}]}
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch.*engine.js"):
                startower_native.stage_sources(startower, root / "cache", root / "stage")
            self.assertFalse((root / "stage/project/src/game/star/engine.js").exists())

    def test_staging_rejects_parent_directory_components(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "project/src").mkdir(parents=True)
            (root / "input.js").write_bytes(b"input")
            work = {"files": [{"path": "project/src/../../input.js",
                               "sha256": sha256(b"input").hexdigest()}]}
            with self.assertRaisesRegex(ValueError, "Invalid source path"):
                startower_native.stage_sources(work, root, root / "stage")

    def test_rejects_effect_mismatch_with_correct_terminal_stats(self):
        expected = {"summary": {"hp": 1241}, "checkpoints": [
            {"step": 1957, "after": {"items.flask": 0}}
        ]}
        actual = {"summary": {"hp": 1241}, "checkpoints": [
            {"step": 1957, "after": {"items.flask": 1}}
        ]}
        with self.assertRaisesRegex(ValueError, "1957"):
            startower_native.verify_report(actual, expected)

    def test_rejects_missing_checkpoint(self):
        expected = {"summary": {}, "checkpoints": [{"step": 146}]}
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            startower_native.verify_report({"summary": {}, "checkpoints": []}, expected)


class StarTowerHealthRulesTests(unittest.TestCase):
    def test_aura_stacks_and_stops_at_one_hp(self):
        self.assertEqual(startower_native.aura_loss(400, [100, 200], shield=False), 300)
        self.assertEqual(startower_native.aura_loss(135, [100, 200], shield=False), 134)
        self.assertEqual(startower_native.aura_loss(1, [200], shield=False), 0)

    def test_shield_prevents_all_adjacent_aura_damage(self):
        self.assertEqual(startower_native.aura_loss(400, [100, 200], shield=True), 0)

    def test_flask_requires_and_consumes_one_use(self):
        self.assertEqual(startower_native.use_flask(221, 2), (442, 1))
        with self.assertRaisesRegex(ValueError, "flask"):
            startower_native.use_flask(221, 0)

    def test_checkpoint_applies_red_potion_before_nonlethal_aura(self):
        step = {"step": 1, "action": {"step": "move", "dir": "left"},
                "before": {"position": [45, 4, 7], "hero.hp": 1, "hero.flags.starShield": False,
                           "move_target": {"pickup": "redPotion", "auras": [200]}},
                "after": {"hero.hp": 51}, "events": [{"type": "aura", "raw": 200, "damage": 200}]}
        self.assertEqual(startower_native.verify_hp_rules([step]), [1])
        step["after"]["hero.hp"] = 251
        with self.assertRaisesRegex(ValueError, "step 1"):
            startower_native.verify_hp_rules([step])


class StarTowerTravelTests(unittest.TestCase):
    def test_compass_rejects_invalid_normal_mode_travel(self):
        before = {"position": [3, 6, 3], "items.compass": 1, "visited": [1, 2, 3, 44, 50],
                  "hiddenMode": None, "target_entry": [5, 10]}
        for target in (0, 51, 44, 50, 4, True, 1.5):
            with self.subTest(target=target), self.assertRaises(ValueError):
                startower_native.travel_state({"step": "compass", "to": target}, before)
        for change in ({"position": [50, 5, 1]}, {"items.compass": 0}, {"target_entry": None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                startower_native.travel_state({"step": "compass", "to": 1}, before | change)

    def test_mirror_requires_an_empty_floor_tile_and_an_item(self):
        before = {"position": [21, 4, 3], "items.mirrorJump": 1}
        for terrain, occupied, stock in (("#", False, 1), (".", True, 1), (".", False, 0)):
            state = before | {"items.mirrorJump": stock,
                              "mirror_target": {"size": 11, "terrain": terrain, "occupied": occupied}}
            with self.subTest(state=state), self.assertRaises(ValueError):
                startower_native.travel_state({"step": "mirror"}, state)

    def test_python_rules_match_the_checked_in_native_observations(self):
        checks = json.loads(startower_native.REFERENCE.read_text(encoding="utf-8"))["checkpoints"]
        self.assertEqual(startower_native.verify_hp_rules(checks), [1957, 3256, 3371])
        self.assertEqual(startower_native.verify_travel_rules(checks), [146, 1886])
