from io import StringIO
import unittest

from mota.datasets import mosaico_native
from mota.ir import IRState


class MosaicoNativeTests(unittest.TestCase):
    def test_walk_and_event_inputs_compare_each_native_position(self):
        initial = IRState(at=(1, 0, 0), hp=20, attack=5, defense=2, keys=(0, 0, 0), gold=1)
        route = [{
            "步行": [{"方向": "右", "踏入": [1, 1, 0], "抵达": [1, 1, 0]}],
            "接触方向": "下", "结算落点": [2, 5, 3],
            "HP": 17, "攻": 5, "防": 2, "钥匙": [0, 1, 0], "金币": 4,
        }]
        commands, expected = mosaico_native.route_trace(initial, route, final_gold=4)
        self.assertEqual(commands, "1 0\n0 1\n")
        console = "1 0 0 20 5 2 1 0 0 0\n1 1 0 20 5 2 1 0 0 0\n2 5 3 17 5 2 4 0 1 0\n"
        mosaico_native.verify_trace("checkpoint", expected, StringIO(console))
        with self.assertRaisesRegex(ValueError, "step 1.*position"):
            mosaico_native.verify_trace("checkpoint", expected, StringIO(console.replace("1 1 0", "1 2 0")))
        with self.assertRaisesRegex(ValueError, "step 2.*gold"):
            mosaico_native.verify_trace("checkpoint", expected, StringIO(console.replace("2 4 0 1 0", "2 3 0 1 0")))

    def test_legacy_route_uses_end_gold_and_rejects_a_short_trace(self):
        initial = IRState(at=(1, 0, 0), hp=20, attack=5, defense=2, keys=(0, 0, 0), gold=1)
        route = [
            {"步行": [], "接触方向": "右", "结算落点": [1, x, 0],
             "HP": 20, "攻": 5, "防": 2, "钥匙": [0, 0, 0]}
            for x in (1, 2)
        ]
        _, expected = mosaico_native.route_trace(initial, route, final_gold=9)
        intermediate = "1 0 0 20 5 2 1 0 0 0\n1 1 0 20 5 2 8 0 0 0\n"
        mosaico_native.verify_trace("checkpoint", expected, StringIO(intermediate + "1 2 0 20 5 2 9 0 0 0\n"))
        with self.assertRaisesRegex(ValueError, "step 2.*missing"):
            mosaico_native.verify_trace("checkpoint", expected, StringIO(intermediate))
