"""Opt-in competition profile assembled from native FVEngine modules.

Works both as ``optisim.strategies.competition_engine:CompetitionEngine`` and
as a flat upload beside ``fv_engine.py``.
"""
try:
    from .fv_engine import FVEngine
except ImportError:  # flat cloud upload
    from fv_engine import FVEngine


class CompetitionEngine(FVEngine):
    """Practice profile; the ordinary FVEngine defaults remain unchanged."""

    def __init__(self, position_limit=100, max_actions_per_s=22, stock_instruments=("PLTR", "UBER", "RDDT"),
                 stock_size=50, stock_min_edge=0.12, stock_exit_edge=0.08, option_min_edge=0.15,
                 option_size=5, option_rebalance_band=0.5, max_quote_sides=3, **kwargs):
        if not (type(position_limit) is int and 1 <= position_limit <= 100
                and type(max_actions_per_s) is int and 1 <= max_actions_per_s <= 25):
            raise ValueError("Optibook permits at most 100 lots per position and 25 order updates per second")
        modules = {
            "dual_arb": {"min_edge": 0.05},
            "stock_futures": {"min_edge": 0.10, "exit_edge": 0.0},
            "fut_mm": {"base": "ASML,SAP", "min_edge": 0.10, "dual_edge": 0.06,
                       "track": True, "skew": 0.002},
            "idx_mm": {"etf_edge": 0.03, "fut_edge": 0.15, "skew": 0.002, "quote_futures": False},
            "stock_reversion": {"instruments": stock_instruments, "size": stock_size,
                                "min_edge": stock_min_edge, "exit_edge": stock_exit_edge},
            "option_take": {"min_edge": 0.25, "size": 5, "max_size": 10,
                            "large_edge": 0.45, "recheck_ms": 3, "rebalance_band": option_rebalance_band},
            "option_mm": {"min_edge": option_min_edge, "size": option_size,
                          "rebalance_band": option_rebalance_band, "max_quote_sides": max_quote_sides},
        }
        kwargs.setdefault("band", (40, 70))
        kwargs.setdefault("idx_band", (40, 70))
        kwargs.setdefault("bandit", True)
        kwargs.setdefault("epoch_s", 10)
        kwargs.setdefault("bandit_hl", 6)
        kwargs.setdefault("prioritize_actions", True)
        kwargs.setdefault("quote_action_reserve", 2)
        super().__init__(modules=modules, position_limit=position_limit,
                         max_actions_per_s=max_actions_per_s, **kwargs)
