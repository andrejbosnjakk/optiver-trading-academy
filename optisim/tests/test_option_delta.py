"""Check simulator group risk against the trading option marks."""

import math
import tempfile
import unittest
from datetime import datetime, timezone

from optisim.common_types import Instrument, InstrumentType, OptionKind
from optisim.data import ASK, BID, to_ns
from optisim.live.guard import Guard, SafeExchange, _Csv
from optisim.sim_exchange import DELTA_GRACE_NS, SimExchange
from optisim.strategies.fv_engine import FVEngine
from optisim.strategies.option_valuation import option_value


NOW = to_ns("2026-11-25 16:15Z")
EXPIRY = datetime(2027, 5, 25, 16, 15, tzinfo=timezone.utc)
RATE = .03


class OptionDeltaTests(unittest.TestCase):
    def exchange(self, *, match=True, option_vol=None):
        defs = {
            "STOCK": Instrument("STOCK", .01, InstrumentType.STOCK, instrument_group="STOCK"),
            "STOCK_CALL": Instrument("STOCK_CALL", .1, InstrumentType.STOCK_OPTION,
                                     expiry=EXPIRY, base_instrument_id="STOCK", instrument_group="STOCK",
                                     strike=100., option_kind=OptionKind.CALL),
            "INDEX_PUT": Instrument("INDEX_PUT", .1, InstrumentType.INDEX_OPTION,
                                    expiry=EXPIRY, index_id="INDEX", instrument_group="INDEX",
                                    strike=100., option_kind=OptionKind.PUT, index_volatility=1.5),
            "F0_OTHER_INDEX": Instrument("F0_OTHER_INDEX", .1, InstrumentType.INDEX_FUTURE,
                                         expiry=EXPIRY, index_id="OTHER", interest_rate=RATE),
            "F1_OTHER_EXPIRY": Instrument("F1_OTHER_EXPIRY", .1, InstrumentType.INDEX_FUTURE,
                                          expiry=EXPIRY.replace(month=4), index_id="INDEX", interest_rate=RATE),
            "F2_MATCH": Instrument("F2_MATCH", .1, InstrumentType.INDEX_FUTURE, expiry=EXPIRY,
                                   index_id="INDEX", instrument_group="INDEX", interest_rate=.04),
        }
        names = [name for name in defs if match or name != "F2_MATCH"]
        kwargs = {} if option_vol is None else {"option_vol": option_vol}
        ex = SimExchange(dict(instruments=names, ts=[]), instrument_defs=defs, **kwargs)
        ex._now = NOW
        for name, price in (("STOCK", 100), ("F0_OTHER_INDEX", 70), ("F1_OTHER_EXPIRY", 130), ("F2_MATCH", 100)):
            if name in ex.instruments:
                self.set_book(ex, name, price)
        return ex

    def set_book(self, exchange, name, price):
        idx = exchange.instruments.index(name)
        for side, offset in ((BID, -10), (ASK, 10)):
            oid = 1 + idx*2 + side
            exchange.book.update(oid, 0)
            exchange.book.add(oid, idx, side, int(price*100)+offset, 100)
        return idx

    def test_metadata_volatility_matching_future_and_event_clock(self):
        ts = to_ns("2027-01-25 16:15Z")
        tau = (EXPIRY.timestamp() - ts/1e9) / (365*86400)
        for override in (None, 2.93):
            with self.subTest(override=override):
                ex = self.exchange(option_vol=override)
                stock = ex.instruments.index("STOCK_CALL")
                index = ex.instruments.index("INDEX_PUT")
                discounted = 100 * math.exp(-.04*tau)
                self.assertAlmostEqual(ex._delta_unit(stock, ts),
                                       option_value(100, 100, tau, RATE, 3.0 if override is None else override, "CALL").delta)
                self.assertAlmostEqual(ex._delta_unit(index, ts),
                                       option_value(discounted, 100, tau, RATE, 1.5, "PUT").delta)

    def test_wrong_index_or_expiry_cannot_replace_the_matching_book(self):
        ex = self.exchange(match=False)
        self.assertEqual(ex._delta_unit(ex.instruments.index("INDEX_PUT")), -.5)

    def test_pending_penalty_rechecks_current_delta(self):
        ex = self.exchange()
        index = ex.instruments.index("INDEX_PUT")
        future = ex.instruments.index("F2_MATCH")
        group = ex._group_of[index]
        self.set_book(ex, "F2_MATCH", 50)
        ex._pos[index] = -100
        ex._pos[future] = 50
        ex._check_delta(index, NOW)
        self.assertEqual(ex._breach_since[group], NOW)

        self.set_book(ex, "F2_MATCH", 150)
        ex._fire_timers(NOW + DELTA_GRACE_NS)
        self.assertEqual(ex.violations["delta_penalty"], 0)
        self.assertIsNone(ex._breach_since[group])
        self.assertEqual(ex.get_positions()["F2_MATCH"], 50)

    def test_shutdown_hedges_actual_option_positions_in_the_same_index(self):
        for already_hedged in (False, True):
            with self.subTest(already_hedged=already_hedged), tempfile.TemporaryDirectory() as logs:
                ex = self.exchange()
                i = ex.instruments.index("INDEX_PUT")
                f = ex.instruments.index("F2_MATCH")
                ex._pos[i] = -90
                target = round(-ex._pos[i] * ex._delta_unit(i) / ex._delta_unit(f))
                if already_hedged:
                    ex._pos[f] = target
                guard = Guard(FVEngine(modules="option_mm"), max_pos=100, log_dir=logs)
                try:
                    guard.safe = SafeExchange(ex, guard)
                    guard._kill_started_ns = NOW
                    guard._shutdown_step(ex)
                    if already_hedged:
                        self.assertTrue(guard.stopped)
                        self.assertEqual(ex.actions_log, [])
                    else:
                        self.assertEqual(len(ex.fills_log), 1)
                        self.assertIn(ex.fills_log[0][1], ("F1_OTHER_EXPIRY", "F2_MATCH"))
                    self.assertEqual(ex.get_positions()["F0_OTHER_INDEX"], 0)
                finally:
                    for log in vars(guard).values():
                        if isinstance(log, _Csv):
                            log.close()


if __name__ == "__main__":
    unittest.main()
