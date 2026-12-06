"""Replay OB5X option takes through the team's shared allocator."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from optisim.data import load_events
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import Ctx, FVEngine, OptionTake
from optisim.tests.test_option_valuation import START, write_books


CALL = "OB5X_202703_100C"
PUT = "OB5X_202703_100P"
FUTURE = "OB5X_202703_F"
OTHER_EXPIRY = "OB5X_202706_F"
STOCK_CALL = "ASML_202703_075C"
HIGH_CALL = "OB5X_202703_120C"
LOW_PUT = "OB5X_202703_080P"


class OptionTakeTests(unittest.TestCase):
    def exchange(self, *, one_sided=(), option_depth=7, future_depth=5, latency_ms=0, peer_books=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            peer_books = peer_books or {}
            write_books(path, ["ASML", STOCK_CALL, CALL, PUT, FUTURE, OTHER_EXPIRY, *peer_books],
                        one_sided=one_sided)
            file = path / "orders.parquet"
            rows = pq.read_table(file).to_pylist()
            for row in rows:
                if row["instrument_id"] in (CALL, PUT):
                    row["volume"] = option_depth
                if row["instrument_id"] == FUTURE:
                    row["volume"] = future_depth
                if row["instrument_id"] == PUT:
                    row["price"] = 89.9 if row["side"] == "bid" else 90.1
                if row["instrument_id"] in peer_books:
                    bid, ask = peer_books[row["instrument_id"]]
                    row["price"] = bid if row["side"] == "bid" else ask
            pq.write_table(pa.Table.from_pylist(rows), file)
            return SimExchange(load_events(path), latency_ms=latency_ms)

    def advance(self, engine, exchange, ms):
        exchange._now = START + ms * 1_000_000
        exchange._advance_to(exchange._now)
        engine.on_tick(exchange)

    def test_default_entry_hurdle_is_enforced_by_the_allocator(self):
        opportunities = OptionTake.opportunities

        for edge, expected_position in ((0.24, 0), (0.25, 0), (0.27, 5)):
            with self.subTest(edge=edge):
                def with_edge(strategy, ctx):
                    return [replace(o, edge=edge) for o in opportunities(strategy, ctx)
                            if o.instrument == CALL and o.side == "bid"]

                engine = FVEngine(modules="option_take")
                exchange = self.exchange()
                with patch.object(OptionTake, "opportunities", with_edge):
                    self.advance(engine, exchange, 0)
                self.assertEqual(exchange.get_positions()[CALL], expected_position)
                self.assertFalse(any(exchange.violations.values()))

    def test_takes_both_sides_and_hedges_in_the_matching_future(self):
        engine = FVEngine(modules="option_take", max_actions_per_s=3)
        exchange = self.exchange()
        self.advance(engine, exchange, 0)
        # Both fills and the net hedge must be processed before the next strategy tick.
        self.assertEqual(engine.stats["option_take"]["fills"], 2)
        self.assertEqual(exchange.get_positions()[FUTURE], -5)
        self.advance(engine, exchange, 100)
        positions = exchange.get_positions()
        self.assertEqual(set(engine.option_valuation.rows), {CALL, PUT})
        self.assertEqual(positions[CALL], 5)
        self.assertEqual(positions[PUT], -5)
        self.assertEqual(positions[FUTURE], -5)
        self.assertEqual(positions[OTHER_EXPIRY], 0)
        self.assertEqual(positions[STOCK_CALL], 0)
        self.assertEqual(engine.stats["option_take"]["fills"], 2)
        self.assertEqual(len(exchange.actions_log), 3)
        self.assertTrue(all(action[7] == 5 for action in exchange.actions_log))
        self.assertTrue(all(action[8] == "ioc" for action in exchange.actions_log))
        self.assertFalse(any(exchange.violations.values()))

    def test_hedging_and_taking_share_marks_only_within_the_same_context(self):
        engine = FVEngine(modules="option_take")
        exchange = self.exchange()
        self.advance(engine, exchange, 0)
        self.assertEqual(exchange.get_positions()[CALL], 5)
        valuation = engine.option_valuation

        with patch.object(valuation, "mark", wraps=valuation.mark) as mark:
            self.advance(engine, exchange, 100)
            rows = valuation.rows
            self.assertEqual(mark.call_count, len(valuation.sources))

            # A new pass captures a fresh context even when the clock is unchanged.
            self.advance(engine, exchange, 100)
            self.assertEqual(mark.call_count, 2 * len(valuation.sources))
            self.assertIsNot(valuation.rows, rows)

    def test_ten_lots_require_edge_and_depth_on_both_legs(self):
        for option_depth, hedge_depth, threshold, expected in (
            (12, 12, 0.45, 10), (7, 12, 0.45, 5), (12, 1, 0.45, 5), (12, 12, 70, 5),
        ):
            with self.subTest(option_depth=option_depth, hedge_depth=hedge_depth, threshold=threshold):
                ex = self.exchange(option_depth=option_depth, future_depth=hedge_depth)
                ex._advance_to(START)
                module = OptionTake(max_size=10, large_edge=threshold)
                defs = ex.get_instruments()
                module.setup(defs)
                ctx = Ctx(ex, defs, module.inputs, START)
                order = next(o for o in module.opportunities(ctx) if o.instrument == CALL and o.side == "bid")
                self.assertEqual(order.size, expected)

    def test_delayed_take_checks_the_current_book_after_the_first_order(self):
        ex = self.exchange(latency_ms=5)
        original = ex.insert_order

        def remove_other_option_after_first_order(*args, **kwargs):
            reply = original(*args, **kwargs)
            for oid, (code, *_state) in list(ex.book.orders.items()):
                if ex.instruments[code] in (CALL, PUT):
                    ex.book.update(oid, 0)
            return reply

        engine = FVEngine([OptionTake(recheck_ms=3)])
        with patch.object(ex, "insert_order", side_effect=remove_other_option_after_first_order):
            self.advance(engine, ex, 0)
        self.assertEqual(sum(action[3] in (CALL, PUT) for action in ex.actions_log), 1)
        self.assertTrue(any(action[3] == FUTURE and action[9] for action in ex.actions_log))
        self.assertEqual(engine.stats["option_take"]["stale_takes_skipped"], 1)

    def test_cross_strike_clip_requires_live_confirmation_and_depth(self):
        for size, option_depth, hedge_depth, peer, expected in (
            (15, 20, 20, True, 15), (20, 20, 20, True, 20),
            (20, 17, 20, True, 10), (20, 20, 8, True, 10), (20, 20, 20, False, 10),
        ):
            with self.subTest(size=size, depth=option_depth, hedge_depth=hedge_depth, peer=peer):
                ex = self.exchange(option_depth=option_depth, future_depth=hedge_depth,
                                   peer_books={HIGH_CALL: (20.0, 20.2)} if peer else None)
                ex._advance_to(START)
                defs = ex.get_instruments()
                module = OptionTake(max_size=10, cross_strike_size=size, recheck_ms=3)
                module.setup(defs)
                ctx = Ctx(ex, defs, module.inputs, START)
                order = next(o for o in module.opportunities(ctx) if o.instrument == CALL and o.side == "bid")
                self.assertEqual(order.size, expected)
                if expected > 10:
                    for oid, (code, *_state) in list(ex.book.orders.items()):
                        if ex.instruments[code] == HIGH_CALL:
                            ex.book.update(oid, 0)
                    self.assertEqual(module.recheck(order, ex, defs, START).size, 10)

    def test_call_and_put_vertical_bounds_check_both_trade_directions(self):
        ex = self.exchange(peer_books={HIGH_CALL: (20.0, 20.2), LOW_PUT: (20.0, 20.2)})
        ex._advance_to(START)
        defs = ex.get_instruments()
        module = OptionTake(max_size=10, cross_strike_size=20)
        module.setup(defs)
        ctx = Ctx(ex, defs, module.inputs, START)
        for iid in (CALL, PUT):
            with self.subTest(instrument=iid):
                row = module.valuation.mark(iid, ctx)
                self.assertTrue(module._cross_strike_confirms(ctx, iid, row, "bid", 19.8))
                self.assertFalse(module._cross_strike_confirms(ctx, iid, row, "bid", 20.1))
                self.assertTrue(module._cross_strike_confirms(ctx, iid, row, "ask", 41.0))
                self.assertFalse(module._cross_strike_confirms(ctx, iid, row, "ask", 38.0))

    def test_manager_caps_a_confirmed_twenty_lot_take(self):
        opportunities = OptionTake.opportunities

        def call_only(strategy, ctx):
            return [order for order in opportunities(strategy, ctx) if order.instrument == CALL]

        for cap, expected in ((100, 20), (12, 12)):
            with self.subTest(position_limit=cap):
                ex = self.exchange(option_depth=20, future_depth=20, peer_books={HIGH_CALL: (20.0, 20.2)})
                engine = FVEngine([OptionTake(max_size=10, cross_strike_size=20)], position_limit=cap)
                with patch.object(OptionTake, "opportunities", call_only):
                    self.advance(engine, ex, 0)
                    self.advance(engine, ex, 100)
                self.assertEqual(ex.get_positions()[CALL], expected)
                self.assertLess(ex.get_positions()[FUTURE], 0)
                self.assertFalse(any(ex.violations.values()))

    def test_manager_blocks_stale_quotes_and_applies_its_capacity_and_budget(self):
        for label, kwargs, ms, one_sided in (
            ("stale", {}, 1001, ()), ("one-sided", {}, 0, (FUTURE,)),
            ("budget", {"max_actions_per_s": 1}, 0, ()),
        ):
            with self.subTest(label=label):
                engine = FVEngine(modules="option_take", **kwargs)
                exchange = self.exchange(one_sided=one_sided)
                self.advance(engine, exchange, ms)
                self.assertEqual(exchange.actions_log, [])
        engine = FVEngine(modules="option_take", position_limit=1)
        exchange = self.exchange()
        self.advance(engine, exchange, 0)
        self.advance(engine, exchange, 100)
        self.assertEqual(exchange.get_positions()[CALL], 1)
        self.assertEqual(exchange.get_positions()[PUT], -1)
        self.assertTrue(all(action[7] == 1 for action in exchange.actions_log))
        self.assertFalse(any(exchange.violations.values()))


if __name__ == "__main__":
    unittest.main()
