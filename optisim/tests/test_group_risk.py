"""group_risk: the final option quoter's group risk controls on, its quotes off unless option_quote=true."""
from pathlib import Path

import pytest

from optisim.strategies.fv_engine import FVEngine, OptionMM

SCORES = str(Path(__file__).resolve().parents[1] / "experiments/options_comp4/final_option_scores.json")
MODULES = "dual_arb,fut_mm,option_mm,option_take"


def maker(engine):
    return next(m for m in engine.modules if isinstance(m, OptionMM))


def test_group_risk_keeps_controls_and_silences_the_maker():
    engine = FVEngine(MODULES, group_risk=True, option_scores=SCORES)
    assert engine.final_options
    assert maker(engine).opportunities(None) == []


def test_group_risk_with_option_quote_keeps_quoting():
    engine = FVEngine(MODULES, group_risk=True, option_quote=True, option_scores=SCORES)
    assert engine.final_options
    assert "opportunities" not in vars(maker(engine))


def test_default_is_unchanged():
    engine = FVEngine(MODULES)
    assert not engine.final_options


def test_group_risk_needs_scores():
    with pytest.raises(ValueError):
        FVEngine(MODULES, group_risk=True)
