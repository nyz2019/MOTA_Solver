"""Opening oracle comparisons exercise exported records without Node or a source cache."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets import startower_opening_native as native


def example():
    origin = [4, 4, 4]
    altar = [4, 5, 4]
    goal = native.GOALS["startower-1f-to-5f"]
    stair = [4, 4, 3]
    common = {"HP": 1000, "HP变化": 0, "攻": 12, "防": 10, "钥匙": [0, 0, 0],
              "金币": 0, "商店计数": [1], "起格": origin}
    move = {"方向": "右", "踏入": origin, "抵达": origin}
    steps = [common | {"步行": [move], "类别": "shop", "接触方向": "右", "事件位置": altar,
                       "结算落点": origin, "选项索引": 1, "选项": "atk", "花费": 20, "货币": "gold"},
             common | {"步行": [], "类别": "goal", "接触方向": "上", "事件位置": stair, "结算落点": goal}]
    label = {"route": steps, "counts": {"shop": 1, "stat": 0, "monster": 0},
             "final_hp": 1000, "minimum_hp": 1000, "final_gold": 0}
    initial = {"at": [1, 5, 10], "hp": 1000, "attack": 10, "defense": 10, "keys": [0, 0, 0],
               "gold": 0, "shop_counts": [0]}
    record = {"tower": {"id": "startower-1f-to-5f", "goal_event": stair, "terminal_position": goal,
                        "initial": initial}, "label": label}
    state = {"hp": 1000, "atk": 12, "def": 10, "keys": [0, 0, 0], "gold": 0,
             "purchases": 1, "origin": origin}
    observations = [
        state | {"walks": [{"target": origin, "landing": origin, "type": "moved", "pickup": None,
                            "atk": 10, "def": 10, "hp": 1000, "gold": 0, "keys": [0, 0, 0], "purchases": 0}],
                 "interaction": {"target": altar, "landing": origin, "type": "shop", "pickup": None},
                 "cost": 20},
        state | {"walks": [], "interaction": {"target": stair, "landing": goal, "type": "stairs",
                                              "pickup": None}, "cost": None},
    ]
    return record, observations


class OpeningReplayTests(unittest.TestCase):
    def test_rejects_a_native_potion_labeled_as_a_key(self):
        goal = native.GOALS["startower-1f-to-3f"]
        initial = {"at": [1, 5, 10], "hp": 1000, "attack": 10, "defense": 10, "keys": [0, 0, 0],
                   "gold": 0, "shop_counts": []}
        summary = {"tower": {"id": "startower-1f-to-3f", "goal_event": [2, 10, 0],
                             "terminal_position": goal, "initial": initial}}
        stats = {"HP": 1050, "攻": 10, "防": 10, "钥匙": [0, 0, 0], "金币": 0, "步行": []}
        steps = [stats | {"类别": "key", "事件": "redPotion", "起格": [1, 5, 10],
                          "事件位置": [1, 4, 10], "结算落点": [1, 4, 10], "HP变化": 50},
                 stats | {"类别": "goal", "起格": [2, 9, 0], "事件位置": [2, 10, 0],
                          "结算落点": goal, "HP变化": 0}]
        summary["label"] = {"route": steps, "counts": {"monster": 0, "stat": 0}, "final_hp": 1050,
                            "minimum_hp": 1000, "final_gold": 0}
        state = {"walks": [], "hp": 1050, "atk": 10, "def": 10, "keys": [0, 0, 0], "gold": 0, "purchases": 0}
        observations = [
            state | {"origin": [1, 5, 10], "interaction": {"target": [1, 4, 10], "landing": [1, 4, 10],
                                                        "type": "moved", "pickup": "redPotion", "pickupKind": "hp"}},
            state | {"origin": [2, 9, 0], "interaction": {"target": [2, 10, 0], "landing": goal,
                                                       "type": "stairs", "pickup": None}},
        ]
        with self.assertRaisesRegex(ValueError, "pickup category"):
            native.verify_case(summary, observations)

    def test_rejects_incorrect_initial_or_goal_metadata(self):
        record, observed = example()
        record["tower"]["initial"]["gold"] = 10000
        with self.assertRaisesRegex(ValueError, "initial gold"):
            native.verify_case(record, observed)
        record, observed = example()
        record["tower"]["goal_event"] = [4, 4, 5]
        with self.assertRaisesRegex(ValueError, "exported goal event"):
            native.verify_case(record, observed)

    def test_native_controls_are_only_directions_and_purchase_choices(self):
        record, observed = example()
        self.assertEqual(native.actions(record), [{"walk": ["right"], "contact": "right", "choice": "atk"},
                                                  {"walk": [], "contact": "up"}])
        self.assertEqual(native.verify_case(record, observed)["terminal_floor"], 5)
        record["label"]["route"][0]["选项索引"] = -1
        with self.assertRaisesRegex(ValueError, "option"):
            native.actions(record)

    def test_catches_intermediate_disagreements_even_with_identical_terminal_stats(self):
        for key, value in (("cost", 80), ("keys", [0, 0, 1]), ("gold", 20), ("purchases", 2)):
            record, observed = example()
            observed[0][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "step 1"):
                native.verify_case(record, observed)
        record, observed = example()
        observed[0]["walks"][0]["landing"] = [4, 3, 4]
        with self.assertRaisesRegex(ValueError, "walk landing"):
            native.verify_case(record, observed)
        record, observed = example()
        observed[0]["walks"][0]["hp"] -= 1
        with self.assertRaisesRegex(ValueError, "walk hp"):
            native.verify_case(record, observed)
        with self.assertRaisesRegex(ValueError, "event count"):
            native.verify_case(record, observed[:1])

    def test_rejects_substituted_terminal_landing(self):
        record, observed = example()
        record["tower"]["terminal_position"] = [4, 4, 3]
        record["label"]["route"][-1]["结算落点"] = observed[-1]["interaction"]["landing"] = [4, 4, 3]
        with self.assertRaisesRegex(ValueError, "prefix goal"):
            native.verify_case(record, observed)

    def test_requires_both_cases_with_pinned_provenance(self):
        with TemporaryDirectory() as dirname:
            path = Path(dirname) / "routes.jsonl"
            rows = [{"work": {"id": "startower", "revision": native.REVISION}, "tower": {"id": name}}
                    for name in native.GOALS]
            def write(items):
                path.write_text("".join(json.dumps(row) + "\n" for row in items), encoding="utf-8")
            write(rows[::-1])
            self.assertEqual(native.select_records(path), rows)
            write(rows[:1])
            with self.assertRaisesRegex(ValueError, "both"):
                native.select_records(path)
            write(rows + rows)
            with self.assertRaisesRegex(ValueError, "duplicate"):
                native.select_records(path)
            rows[0]["work"]["revision"] = "main"
            write(rows)
            with self.assertRaisesRegex(ValueError, "unpinned"):
                native.select_records(path)
