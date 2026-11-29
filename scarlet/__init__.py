"""Isolated companion research and real-time advisory package for Chronicle of Scarlet (绯红编年史)."""
from .combat import MonsterTraits, compute_battle_loss, select_best_weapon
from .mechanics import (
    BuildModifiers,
    EquipmentItem,
    MapSkillSpec,
    ScarletEnemy,
    ScarletEvent,
    ScarletRegion,
    ScarletSkill,
    ScarletState,
    TalentNode,
    UndoStack,
)
from .planner import (
    advise_scarlet_live,
    best_skill_plan_for_enemy,
    compute_scarlet_radar,
    solve_scarlet_region,
    verify_scarlet_actions,
)
from .userdata import load_scarlet_userdata_summary, parse_godot_cfg

__all__ = [
    "BuildModifiers",
    "EquipmentItem",
    "MapSkillSpec",
    "MonsterTraits",
    "ScarletEnemy",
    "ScarletEvent",
    "ScarletRegion",
    "ScarletSkill",
    "ScarletState",
    "TalentNode",
    "UndoStack",
    "advise_scarlet_live",
    "best_skill_plan_for_enemy",
    "compute_battle_loss",
    "compute_scarlet_radar",
    "load_scarlet_userdata_summary",
    "parse_godot_cfg",
    "select_best_weapon",
    "solve_scarlet_region",
    "verify_scarlet_actions",
]
