from . import evening_report, market, sector, strategy_factor, structure, workspace_data
from .base import build_registry

TOOLS, SKILLS = build_registry(
    (market, evening_report, structure, sector, strategy_factor, workspace_data)
)
_lookup = workspace_data.skill_lookup(SKILLS)
if _lookup.name in TOOLS:
    raise ValueError(f"重复助手工具 {_lookup.name}")
TOOLS[_lookup.name] = _lookup
