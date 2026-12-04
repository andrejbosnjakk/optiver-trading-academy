"""Offline valuation and baseline regression tests (synthetic books, course notebook universe)."""
import math
import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from optisim.backtest import run_backtest
from optisim.analysis.option_values import main as snapshot_main
from optisim.data import to_ns
from optisim.strategies.fv_engine import FVEngine
from optisim.strategies.option_valuation import option_value


START = to_ns("2026-12-03 12:00Z")
OPTIONS = sorted(f"{base}_202703_{strike:03}{kind}"
                 for base, strikes in [("ASML", (50, 75, 100)), ("OB5X", (80, 100, 120))]
                 for strike in strikes for kind in "CP")
STOCKS = "AAPL ASML ASML_DUAL MU NVDA PLTR RDDT SAP SAP_DUAL SNDK TSLA UBER".split()
FUTURES = [f"{base}_{month}_F" for base in ("ASML", "OB5X") for month in (202703, 202706, 202709)]


def write_books(path, names, one_sided=()):
    rows = []
    for iid in sorted(names):
        price = 100.0 if iid.startswith("OB5X") else 65.0
        if iid.endswith("_DUAL"):
            price -= 1
        if iid[-1] in "CP" and iid[-2].isdigit():
            price = 12.0
        for side, offset in [("bid", -0.1), ("ask", 0.1)]:
            if side == "ask" and iid in one_sided:
                continue
            rows.append(dict(timestamp_ns=START, instrument_id=iid, order_id=len(rows) + 1,
                             price=price + offset, volume=5, side=side, action="new", order_type="limit"))
    pq.write_table(pa.Table.from_pylist(rows), path / "orders.parquet")
    pq.write_table(pa.Table.from_pylist([dict(timestamp_ns=START, instrument_id="ASML", trade_id=10000,
                                               price=65., volume=1, aggressor_side="bid")]), path / "trades.parquet")


class OptionValueTests(unittest.TestCase):
    def test_formula_and_sensitivities(self):
        for kind, known_price in [("CALL", 10.4505835722), ("PUT", 5.5735260223)]:
            def value(spot=100., vol=0.2):
                return option_value(spot, 100., 1., 0.05, vol, kind).price

            g = option_value(100., 100., 1., 0.05, 0.2, kind)
            self.assertAlmostEqual(g.price, known_price, places=8)
            h = 0.001
            self.assertAlmostEqual(g.delta, (value(100+h)-value(100-h))/(2*h), places=8)
            self.assertAlmostEqual(g.gamma, (value(100+h)-2*g.price+value(100-h))/h**2, places=6)
            self.assertAlmostEqual(g.vega, (value(vol=.20001)-value(vol=.19999))/.00002, places=6)
        self.assertAlmostEqual(option_value(65, 65, .25, .03, 3, "CALL").price, 35.6489, places=4)

    def test_expiry_and_invalid_inputs(self):
        self.assertEqual(option_value(80, 100, 0, .03, 3, "PUT").price, 20)
        atm = option_value(100, 100, 0, .03, 3, "PUT")
        self.assertEqual((atm.price, atm.delta, atm.gamma, atm.vega), (0., -.5, None, 0.))
        for args in [(0, 100, 1, .03, 3, "CALL"), (100, 100, -1, .03, 3, "PUT"),
                     (100, 100, 1, .03, math.nan, "CALL"), (100, 100, 1, .03, 3, "")]:
            with self.assertRaises(ValueError):
                option_value(*args)

    def test_reference_universe_and_trading_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            names = STOCKS + FUTURES + OPTIONS + ["OB5X_ETF"]
            self.assertEqual(len(names), 31)
            write_books(path, names)
            results = []
            for enabled in (False, True):
                engine = FVEngine(value_options=enabled)
                ex, summary = run_backtest(engine, str(enabled), START, START+10**9, tick_ms=100,
                                           latency_ms=5, data_dir=path, runs_dir=path, verbose=False)
                results.append((ex.actions_log, ex.fills_log, ex.get_positions(), ex.get_cash(), ex.sim_pnl()))
                self.assertEqual(summary["order_actions"], 23)
                self.assertEqual(len(ex.fills_log), 23)
                self.assertAlmostEqual(summary["pnl_mid"], -17.5)
                self.assertFalse(any(ex.violations.values()))
            self.assertEqual(results[0], results[1])

            engine = FVEngine(modules=[], value_options=True)
            ex, _ = run_backtest(engine, "valuation-only", START, START, data_dir=path, runs_dir=path, verbose=False)
            self.assertEqual(ex.actions_log, [])
            marks = engine.option_valuation.rows
            self.assertEqual(sorted(marks), OPTIONS)
            for iid, row in marks.items():
                self.assertEqual(row["status"], "ok")
                self.assertEqual(row["timestamp_ns"], START)
                call, put = marks[iid[:-1]+"C"], marks[iid[:-1]+"P"]
                discount = math.exp(-row["rate"]*row["tau"])
                future = iid.startswith("OB5X")
                self.assertEqual(row["reference"], "OB5X_202703_F" if future else "ASML")
                self.assertAlmostEqual(row["spot"], 100*discount if future else 65)
                self.assertAlmostEqual(call["fair"]-put["fair"], row["spot"]-row["strike"]*discount)
                self.assertAlmostEqual(call["delta"]-put["delta"], 1.)
                self.assertAlmostEqual(row["hedge_delta"], row["delta"]*(discount if future else 1.))

    def test_other_underlying_and_incomplete_chains(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            names = ["SAP", "SAP_202706_050P", "NVDA_202703_100C",
                     "ASML", "ASML_202703_075C", "OB5X_202706_F", "OB5X_202703_080P"]
            write_books(path, names, one_sided=["ASML"])
            e = FVEngine(modules=[], value_options=True)
            run_backtest(e, "missing", START, START, data_dir=path, runs_dir=path, verbose=False)
            rows = e.option_valuation.rows
            self.assertEqual(len(rows), 4)
            self.assertEqual(rows["SAP_202706_050P"]["status"], "ok")
            for iid in ("NVDA_202703_100C", "ASML_202703_075C", "OB5X_202703_080P"):
                self.assertIsNone(rows[iid]["fair"])
                self.assertNotEqual(rows[iid]["status"], "ok")

    def test_snapshot_with_exported_universe(self):
        # Neither the option nor its underlying index needs a recognizable ticker.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            write_books(path, ["ASML", "F1", "F2"])
            common = dict(expiry="2027-03-19 12:00:00", interest_rate=.04, tick_size=.1)
            defs = {
                "F1": dict(common, instrument_id="F1", instrument_type="INDEX_FUTURE", index_id="other"),
                "F2": dict(common, instrument_id="F2", instrument_type="INDEX_FUTURE", index_id="X"),
                "contract": dict(common, instrument_id="contract", instrument_type="INDEX_OPTION",
                                 index_id="X", strike=65., option_kind="PUT", index_volatility=.42),
            }
            export = path / "instruments.json"
            export.write_text(json.dumps(defs))
            args = ["option_values", str(path), "--at", "2026-12-03 12:00Z", "--definitions", str(export)]
            out = io.StringIO()
            with patch("sys.argv", args), redirect_stdout(out):
                snapshot_main()
            row, = csv.DictReader(io.StringIO(out.getvalue()))
            self.assertEqual((row["instrument"], row["status"], row["reference"]), ("contract", "ok", "F2"))
            self.assertEqual((row["rate"], row["volatility"], row["bid"], row["ask"]), ("0.04", "0.42", "", ""))


if __name__ == "__main__":
    unittest.main()
