"""Domain-partitioned FastAPI routers for YC_Trading."""

from quant_system.api.routers.ops_and_infra import build_ops_and_infra_router
from quant_system.api.routers.playbook_and_strategy import build_playbook_and_strategy_router

__all__ = [
    "build_ops_and_infra_router",
    "build_playbook_and_strategy_router",
]
