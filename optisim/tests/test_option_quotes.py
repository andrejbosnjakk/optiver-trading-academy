"""Option quotes through the production allocator on synthetic order books."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
from optisim.data import load_events
from optisim.exchange_responses import DeleteOrderResponse
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import DEFAULT_ON, FVEngine
from optisim.tests.test_option_valuation import OPTIONS, STOCKS, FUTURES, START, write_books


class OptionQuoteTests(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            write_books(path, OPTIONS + STOCKS + FUTURES + ["OB5X_ETF"])
            self.ex = SimExchange(load_events(path), latency_ms=0, order_feed=True)
        self.engine = FVEngine(modules={"option_mm": {"max_age_ms": 5000}}, position_limit=30)

    def advance(self, ms):
        self.ex._now = START + ms * 1_000_000
        self.ex._advance_to(self.ex._now)
        self.engine.on_tick(self.ex)

    def test_asml_quote_requires_room_under_the_hedged_exposure_cap(self):
        contract = "ASML_202703_075C"
        self.engine = FVEngine(modules={"option_mm": {"underlying": "ASML"}}, position_limit=95)
        self.ex._pos[self.ex._code["ASML"]] = 90
        self.advance(0)

        self.assertEqual(self.engine._capacity("ASML", "bid"), 5)
        self.assertEqual(self.engine._option_hedge_room("ASML", "bid"), 0)
        self.assertEqual({o.side for o in self.ex.get_outstanding_orders(contract).values()}, {"bid"})

    def test_all_options_budget_retention_and_stale_withdrawal(self):
        self.advance(0)
        self.assertEqual(len(self.ex.actions_log), 20)
        self.advance(1001)
        self.assertEqual(len(self.engine._quotes), 2 * len(OPTIONS))
        for iid in OPTIONS:
            orders = list(self.ex.get_outstanding_orders(iid).values())
            self.assertEqual({o.side for o in orders}, {"bid", "ask"})
            fair = self.engine.option_valuation.rows[iid]["fair"]
            for order in orders:
                self.assertAlmostEqual(order.price * 10, round(order.price * 10))
                self.assertLessEqual(order.volume, 3)
                if order.side == "bid":
                    self.assertLess(order.price, min(fair, 12.1))
                else:
                    self.assertGreater(order.price, max(fair, 11.9))
        first = dict(self.engine._quotes)
        self.advance(1010)
        self.assertEqual(first, self.engine._quotes)
        self.assertEqual(len(self.ex.actions_log), 24)
        self.advance(5010)
        self.advance(6011)
        self.assertFalse(any(self.ex.get_outstanding_orders(i) for i in OPTIONS))
        self.assertFalse(any(self.ex.violations.values()))

    def test_options_alongside_default_modules(self):
        modules = dict.fromkeys(DEFAULT_ON)
        # The fixture has deliberately unrealistic parity and ETF prices. Keep
        # those takes from consuming the entire synthetic index reference book.
        modules.update(pcp={"min_edge": 1000}, etf_futures={"min_edge": 1000}, option_mm={"max_age_ms": 5000})
        self.engine = FVEngine(modules=modules)
        for ms in range(0, 2050, 50):
            self.advance(ms)
        self.assertEqual(set(self.engine.option_valuation.rows), set(OPTIONS))
        self.assertTrue(any(self.ex.get_outstanding_orders(iid) for iid in OPTIONS))
        self.assertGreater(self.engine.stats["dual_arb"]["takes"], 0)
        times = [action[0] for action in self.ex.actions_log]
        for now in times:
            self.assertLessEqual(sum(now - 10**9 < ts <= now for ts in times), self.engine.budget)
        self.assertFalse(any(self.ex.violations.values()))

    def test_asml_timing_uses_preceding_contract_and_withdraws_at_expiry(self):
        source, target = "ASML_202703_050C", "ASML_202703_050P"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            write_books(path, OPTIONS + STOCKS + FUTURES)
            file = path / "orders.parquet"
            rows = pq.read_table(file).to_pylist()
            rows.extend(dict(timestamp_ns=START + ms * 1_000_000, instrument_id=source, order_id=1000 + ms,
                             price=1., volume=lots, side="bid", action="new", order_type="ioc")
                        for ms, lots in ((1, 10), (10, 48), (100, 48)))
            pq.write_table(pa.Table.from_pylist(rows), file)
            self.ex = SimExchange(load_events(path), latency_ms=0, order_feed=True)
        settings = {"underlying": "ASML", "sweep_window_ms": [15, 75]}
        self.engine = FVEngine(modules={"option_mm": settings})
        for ms in (0, 5, 10, 24):
            self.advance(ms)
            self.assertEqual(self.engine._quotes, {})
        self.advance(25)
        self.assertEqual(set(self.engine._quotes), {(target, "bid"), (target, "ask")})
        self.assertTrue(all(iid.startswith("ASML_") for iid in self.engine.option_valuation.sources))
        self.advance(85)
        self.assertEqual(self.ex.get_outstanding_orders(target), {})
        # A buffered event that is already stale must not open another window.
        self.advance(185)
        self.assertEqual(self.engine._quotes, {})
        self.assertEqual(self.engine.option_mm.sweep_signals, 1)

    def test_refused_cancel_is_retried(self):
        self.advance(0)
        iid, side = next(iter(self.engine._quotes))
        oid = self.engine._quotes[iid, side]
        with patch.object(self.ex, "delete_order", return_value=DeleteOrderResponse(False, "refused")):
            self.advance(5100)
        self.assertEqual(self.engine._quotes[iid, side], oid)
        self.assertIn(oid, self.ex.get_outstanding_orders(iid))
        self.advance(6200)
        self.assertNotIn(oid, self.ex.get_outstanding_orders(iid))

    def test_dynamic_credit_fill_and_missing_reference(self):
        iid = "ASML_202703_075P"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            write_books(path, ["ASML", iid])
            file = path / "orders.parquet"
            rows = pq.read_table(file).to_pylist()
            # Widen the hedge market symmetrically, preserving its midpoint.
            for row in rows[:2]:
                rows.append(dict(row, timestamp_ns=START+100_000_000, action="cancelled", volume=0))
                rows.append(dict(row, timestamp_ns=START+100_000_000, order_id=100+row["order_id"],
                                 price=60. if row["side"] == "bid" else 70.))
            # A public buyer sweeps historical offers, then our three-lot put ask.
            rows.append(dict(rows[0], timestamp_ns=START+300_000_000, order_id=200, side="bid",
                             instrument_id=iid, price=200., volume=8, order_type="ioc"))
            rows.append(dict(rows[1], timestamp_ns=START+400_000_000, order_id=102,
                             action="cancelled", volume=0))
            pq.write_table(pa.Table.from_pylist(rows), file)
            self.ex = SimExchange(load_events(path), latency_ms=0, order_feed=True)
        self.advance(0)
        ask = self.engine._quotes[iid, "ask"]
        initial = self.ex.get_outstanding_orders(iid)[ask].price
        self.advance(100)
        self.advance(101)
        new_ask = self.engine._quotes[iid, "ask"]
        self.assertNotEqual(ask, new_ask)
        self.assertGreater(self.ex.get_outstanding_orders(iid)[new_ask].price, initial)
        self.advance(300)
        self.assertEqual(self.ex.get_positions()[iid], -3)
        self.assertLess(self.ex.get_positions()["ASML"], 0)
        self.advance(400)
        self.assertFalse(self.ex.get_outstanding_orders(iid))
        self.assertFalse(any(self.ex.violations.values()))

    def test_shared_positions_and_existing_orders(self):
        self.engine = FVEngine(modules="option_mm", position_limit=5)
        self.ex._now = START
        self.ex._advance_to(START)
        iid = OPTIONS[0]
        self.ex.insert_order(iid, price=1., volume=4, side="bid", order_type="limit")
        self.advance(0)
        bids = [o for o in self.ex.get_outstanding_orders(iid).values() if o.side == "bid"]
        self.assertLessEqual(sum(o.volume for o in bids), 5)
        reservations = {}
        for (inst, side), oid in self.engine._quotes.items():
            ref, delta = self.engine._take_plans[oid][1][0][0]
            key = (ref, (side == "bid") == (delta > 0))
            size = self.ex.get_outstanding_orders(inst)[oid].volume
            reservations[key] = reservations.get(key, 0) + size * abs(delta)
        self.assertTrue(reservations)
        self.assertLessEqual(max(reservations.values()), 5.0000001)

    def test_delta_rebalances_on_both_references_with_partial_fills(self):
        pairs = {"ASML": "ASML_202703_100P", "OB5X_202703_F": "OB5X_202703_120P"}
        self.engine = FVEngine(modules={"option_mm": {"dynamic": False, "max_age_ms": 5000},
                                        "idx_mm": {}, "dual_arb": {"min_edge": 1000}},
                               band=(0, 0.5))
        ns_per_ms = 1_000_000
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            write_books(path, ["ASML_DUAL", *pairs, *pairs.values()])
            file = path / "orders.parquet"
            original = pq.read_table(file).to_pylist()
            rows = list(original)
            for idx, (ref, option) in enumerate(pairs.items()):
                bid, ask = (row for row in original if row["instrument_id"] == ref)
                rows.append(dict(bid, timestamp_ns=START+100*ns_per_ms, order_id=200+idx,
                                 instrument_id=option, price=200., volume=8, order_type="ioc"))
                for row in (bid, ask):
                    rows.append(dict(row, timestamp_ns=START+1000*ns_per_ms, action="cancelled", volume=0))
                    rows.append(dict(row, timestamp_ns=START+1000*ns_per_ms,
                                     order_id=100+row["order_id"], volume=1,
                                     price=4. + (0.1 if row["side"] == "ask" else -0.1)))
                rows.append(dict(bid, timestamp_ns=START+1250*ns_per_ms, order_id=300+idx,
                                 price=3.9, volume=5))
                rows.append(dict(ask, timestamp_ns=START+2250*ns_per_ms, order_id=400+idx,
                                 price=4.1, volume=5))
                rows.append(dict(ask, timestamp_ns=START+2250*ns_per_ms, order_id=500+idx,
                                 instrument_id=option, price=0.1, volume=8, order_type="ioc"))
            pq.write_table(pa.Table.from_pylist(rows), file)
            self.ex = SimExchange(load_events(path), latency_ms=0, order_feed=True)

        self.advance(0)
        self.advance(100)
        initial = self.ex.get_positions()
        for ref, option in pairs.items():
            self.assertEqual(initial[option], -3)
            self.assertEqual(initial[ref], -1)
        self.advance(1000)
        for ref, option in pairs.items():
            self.assertEqual(self.ex.get_positions()[option], -3)
            self.assertEqual(self.ex.get_positions()[ref], -2)
            self.assertEqual(self.engine.owed[ref], -1)
        for group in ("ASML", "OB5X"):
            self.assertAlmostEqual(self.engine._group_delta(group, START+1000*ns_per_ms), 0)
        self.advance(1250)
        self.advance(1300)
        for ref, option in pairs.items():
            self.assertEqual(self.ex.get_positions()[option], -3)
            self.assertEqual(self.ex.get_positions()[ref], -3)
            self.assertEqual(self.engine.owed[ref], 0)
        self.advance(2250)
        for ref, option in pairs.items():
            self.assertEqual(self.ex.get_positions()[option], 0)
            self.assertEqual(self.ex.get_positions()[ref], 0)
            self.assertEqual(self.engine.owed[ref], 0)
        self.assertFalse(any(self.ex.violations.values()))


if __name__ == "__main__":
    unittest.main()
