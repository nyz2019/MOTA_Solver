"""Isolated companion research and real-time advisory package for Chronicle of Scarlet (绯红编年史)."""
from .mechanics import (
    BuildModifiers,
    EquipmentItem,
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
)

__all__ = [
    "BuildModifiers",
    "EquipmentItem",
    "ScarletEnemy",
    "ScarletEvent",
    "ScarletRegion",
    "ScarletSkill",
    "ScarletState",
    "TalentNode",
    "UndoStack",
    "advise_scarlet_live",
    "best_skill_plan_for_enemy",
    "compute_scarlet_radar",
    "solve_scarlet_region",
]
