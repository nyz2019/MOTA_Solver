import random
import unittest

from mota.fast_kernel import (
    HAS_C_KERNEL,
    batch_battle_loss_fast,
    battle_loss_fast,
    battle_loss_py,
)
from mota.ir import EventIR, IRState, StaticTowerIR


class FastKernelParityTests(unittest.TestCase):
    def test_randomized_bit_for_bit_parity_across_all_enemy_formats(self):
        rng = random.Random(20261129)
        enemies = []
        for _ in range(300):
            hp = rng.randint(1, 5000)
            eatk = rng.randint(0, 800)
            edef = rng.randint(0, 400)
            xp = rng.randint(0, 50)
            first = rng.choice((0, 1, 2))
            magic = rng.choice((False, True, 0, 0.25, 0.5, 1.0))
            hits = rng.choice((1, 2, 3, 4))
            solid = rng.choice((0, 1, 2))
            gold = rng.randint(0, 100)
            fmt = rng.choice((7, 8, 9, 10))
            if fmt == 7:
                enemies.append((hp, eatk, edef, xp, first, magic, hits))
            elif fmt == 8:
                enemies.append((hp, eatk, edef, xp, first, magic, hits, solid))
            elif fmt == 9:
                enemies.append((hp, eatk, edef, xp, first, magic, hits, solid, gold))
            else:
                extra = (
                    rng.choice((0.0, 0.5, 0.9)),
                    rng.choice((0.0, 0.1, 0.25)),
                    rng.choice((0, 1, 2, 3)),
                    rng.choice((0.0, 1.0, 3.0)),
                )
                enemies.append((hp, eatk, edef, xp, first, magic, hits, solid, gold, extra))

        for diff_idx, diff in enumerate(("hard", "normal", "easy")):
            attack = rng.randint(1, 500)
            defense = rng.randint(0, 300)
            ward = rng.randint(0, 200)
            batch = batch_battle_loss_fast(enemies, attack, defense, ward, diff)
            for idx, enemy in enumerate(enemies):
                expected = battle_loss_py(enemy, attack, defense, ward, diff_idx)
                got_single = battle_loss_fast(enemy, attack, defense, ward, diff)
                self.assertEqual(got_single, expected, msg=f"single mismatch diff={diff} enemy={enemy}")
                self.assertEqual(batch[idx], expected, msg=f"batch mismatch diff={diff} enemy={enemy}")

    def test_ir_battle_loss_matches_pure_python_reference(self):
        cells = {(1, 0, 0), (1, 1, 0)}
        events = [EventIR(1, (1, 1, 0), "goal", False, "通关口")]
        ir = StaticTowerIR(
            name="kernel_parity",
            cells=cells,
            portals={},
            events=events,
            initial=IRState((1, 0, 0), 500, 30, 15, 20, 0, 0, (0, 0, 0), 0),
            boss_at=(1, 1, 0),
            exit_at=(-1, -1, -1),
            difficulty="normal",
            use_ward=True,
        )
        enemy10 = (180, 45, 12, 5, 1, 0.5, 2, 0, 20, (0.9, 0.15, 3, 2.0))
        expected = battle_loss_py(enemy10, 30, 15, 20, 1)
        self.assertEqual(ir.battle_loss(enemy10, 30, 15, 20), expected)
        self.assertIsInstance(HAS_C_KERNEL, bool)


if __name__ == "__main__":
    unittest.main()
