"""Engine adapters converting specific Magic Tower formats into StaticTowerIR."""
from .lightq import load_lightq_necropolis, load_lightq_tip
from .rmxp_7630 import load_rmxp_7630

__all__ = ["load_lightq_tip", "load_lightq_necropolis", "load_rmxp_7630"]
