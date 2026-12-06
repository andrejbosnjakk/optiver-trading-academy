"""Guard: realised pnl since start (average cost) and the max_realised_loss kill switch."""
import tempfile
from types import SimpleNamespace as NS

from optisim.live.guard import Guard


class FakeEx:
    def __init__(self, pos, mid):
        self.pos, self.mid = pos, mid

    def get_positions(self):
        return dict(self.pos)

    def get_last_price_book(self, inst):
        m = self.mid.get(inst)
        return None if m is None else NS(bids=[NS(price=m - 0.01)], asks=[NS(price=m + 0.01)])


def guard(**kw):
    return Guard(NS(on_tick=lambda ex: None), log_dir=tempfile.mkdtemp(), **kw)


def test_average_cost():
    g = guard()
    ex = FakeEx({"MU": 10}, {"MU": 30.0})
    g._rebase_book(ex)                       # held 10 at start, costed at mid 30
    g._realise(ex, "MU", -15, 31.0)          # close 10 at +1, open short 5 at 31
    assert abs(g.realised - 10.0) < 1e-9 and g._book["MU"] == [-5, 31.0]
    g._realise(ex, "MU", -5, 33.0)           # short 10 at avg 32
    g._realise(ex, "MU", 10, 30.0)           # cover at 30: +20
    assert abs(g.realised - 30.0) < 1e-9 and g._book["MU"] == [0, 0.0]
    g._realise(ex, "PLTR", 95, 10.0)
    g._realise(ex, "PLTR", -190, 9.9)        # flip: -9.5 realised, short 95 at 9.9
    assert abs(g.realised - 20.5) < 1e-9 and g._book["PLTR"] == [-95, 9.9]


def test_unknown_start_cost():
    g = guard()
    ex = FakeEx({"MU": 10}, {})
    g._rebase_book(ex)                       # no book: cost taken at the first fill, nothing realised
    g._realise(ex, "MU", -10, 31.0)
    assert g.realised == 0.0


def test_kill_switch():
    g = guard(max_loss=1e9, max_realised_loss=100)
    ex = FakeEx({}, {"MU": 30.0})
    ex.get_pnl = lambda valuations=None: 0.0
    ex.get_positions_and_cash = lambda: {"MU": {"volume": 0, "cash": 0.0}}
    g._rebase_book(ex)
    g._realise(ex, "MU", 100, 30.0)
    g._realise(ex, "MU", -100, 28.9)         # -110 realised
    g._kill_started_ns = None
    g._event = lambda *a, **k: None
    g._pnl_check(ex, 0)
    assert g.kill_reason and "realised" in g.kill_reason


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
