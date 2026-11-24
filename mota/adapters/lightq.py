"""Adapters from audited LightQ RMXP towers to StaticTowerIR."""
from pathlib import Path

from ..ir import EventIR, StaticTowerIR
from ..lightq_hard import PackedTower
from ..lightq_necropolis import Necropolis, load_entry
from ..lightq_sample import DATA
from ..paths import REPLAY_DIR
from ..rgss import load, string


def _enemy_display_names():
    enemy_path = DATA / "Enemy.rxdata"
    if not enemy_path.exists():
        return {}
    enemies = load(enemy_path)
    names = {}
    for eid in range(1, len(enemies)):
        enemy = enemies[eid]
        if enemy is not None and hasattr(enemy, "name"):
            display = string(enemy.name)
            names[f"怪物{eid:03d}"] = display
            names[f"怪物{eid}"] = display
    return names


def _from_packed_tower(tower, name, key_names, objective="full_clear"):
    display_names = _enemy_display_names()
    events = [
        EventIR(
            id=e.id,
            at=e.at,
            kind=e.kind,
            value=e.value,
            name=e.name,
            display_name=display_names.get(e.name, "") if e.kind == "monster" else "",
        )
        for e in tower.events
    ]
    return StaticTowerIR(
        name=name,
        cells=tower.cells,
        portals=tower.portals,
        events=events,
        initial=tower.initial,
        boss_at=tower.boss_at,
        exit_at=tower.exit_at,
        objective=objective,
        growth=tower.growth,
        difficulty=tower.difficulty,
        use_ward=True,
        gate_at=tower.gate_at,
        sentry_events=tower.sentry_events,
        key_names=key_names,
        metadata={"zero_keys_on_exit": True, "source": name},
    )


def load_lightq_tip(difficulty="hard", objective="full_clear"):
    """Load 《光明崎岖第二公测版》 尖角塔 into StaticTowerIR."""
    tower = PackedTower(difficulty=difficulty)
    return _from_packed_tower(
        tower,
        name=f"lightq_tip_{difficulty}",
        key_names=("黄", "蓝", "红"),
        objective=objective,
    )


def load_lightq_necropolis(entry_path=REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json", objective="full_clear"):
    """Load 《光明崎岖第二公测版》 死灵之塔 (Hard) into StaticTowerIR."""
    tower = Necropolis(load_entry(Path(entry_path)))
    return _from_packed_tower(
        tower,
        name="lightq_necropolis_hard",
        key_names=("黄", "蓝", "红", "绿"),
        objective=objective,
    )
