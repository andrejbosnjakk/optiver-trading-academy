"""Fair value -> take -> hedge engine: modules report opportunities, one allocator decides.

Modules (below) only look at the books and return Opp objects:
  instrument, side, limit price, max size, edge per lot (currency, vs fair / the hedge's executable
  price), and hedge plans. A plan is a list of (hedge instrument, ratio): a fill of q lots
  (+q bought, -q sold) creates an owed hedge of -q * ratio in that instrument. Several plans are
  alternatives, best first (e.g. hedge ETF with index futures, otherwise with the stocks).
  kind 'take' = IOC now; kind 'quote' = keep a passive order there.

The allocator, every tick:
  1. turns new own fills into owed hedges (orders it sent: take -> plan, hedge -> owed shrinks)
  2. sends owed hedges first (IOC at best opposite price +- hedge_slack); fractional ratios
     accumulate and go out as whole lots
  3. ranks take opportunities by edge; requires edge > min_edge * (1 + unwind * p / max_pos),
     p = position in the trade's direction (adding needs more edge, reducing less)
  4. sizes each one by the worst case (position + owed hedges + open orders on that side) against
     max_pos on the instrument AND on every hedge leg, using fresh positions after every trade,
     so the best edges get the capacity first; then fires the IOC and its hedges immediately
  5. with the action budget left (20/s overall, hedges first), maintains quotes: one order per
     instrument and side, requote only when the price changes, amend the size where possible

Standalone file (no optisim imports): runs unchanged in the sim and live (behind guard.py).
"""
import math
import statistics
import sys
import time
from collections import deque, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

R = 0.03
INDEX = "OB5X"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_US = timedelta(microseconds=1)


def now_ns(exchange):
    return exchange.sim_time_ns() if hasattr(exchange, "sim_time_ns") else time.time_ns()


def _type(inst):
    t = inst.instrument_type
    return getattr(t, "name", t)


HEDGED_LIMIT = 90
TAKER_RECOVERY_CAP = 45
TAKER_STARVED_NS = 250_000_000        # options stay off this long after a 625 detection lacked budget
TAKER_CAP_NS = 5_000_000_000
TAKER_REPEAT_NS = 30_000_000_000
MU_UBER_LIMIT = 95
STOCK_MM_TAKER_ROOM = 30              # stock_mm leaves this much of the pair / index caps to the 625 taker
MU_UBER_STOCKS = ("MU", "UBER")
# per_underlying_hedged for standalone stocks: value_A = pos_A + beta * (mid_B / mid_A) * pos_B, fitted on the
# exchange's notices (runs/latest_20261206/deploy18_delta_audit.py): MU-UBER 13 notices (0.81), PLTR-SNDK the 7
# logs19 notices (1.0974, all within 0.2 lots). The pre-trade limit keeps |value_A| <= 95 on the worst case.
SHARED_LIMIT_PAIRS = {"MU": ("UBER", 0.81), "PLTR": ("SNDK", 1.0974)}
ETF_HEDGE_WEIGHTS = {"TSLA": 2.2453889 * 0.0625, "NVDA": 0.9532062 * 0.0625,
                     "AAPL": 0.129 * 0.0625}   # AAPL: weight ~119-129 / divisor 1000, upper end (no notices yet)
# The same limit also counts OB5X futures (0.25 index units a lot) and OB5X options (0.25 x delta a lot): live22's 19
# TSLA notices (10:45:44-10:46:17), where one OB5X_202706_F lot moved the value 0.57 = 2.245 x 0.25 and one deep ITM
# OB5X_202703_080C lot 0.53-0.56. value = own + w x (0.0625 ETF + 0.25 futures + 0.25 delta options).
INDEX_UNIT = {"INDEX_TRACKING_ETF": 1.0, "INDEX_FUTURE": 4.0, "INDEX_OPTION": 4.0}   # x the ETF weight


class _HedgedExposure:
    """Bounds over every combination of fills of working and newly queued orders."""

    def __init__(self, engine):
        exchange = engine._ex
        self.legs = {stock: [(stock, 1.0)] for stock, definition in engine.defs.items()
                     if _type(definition) == "STOCK"}
        self.legs["OB5X_ETF"] = list(ETF_HEDGE_WEIGHTS.items())
        for inst, definition in engine.defs.items():
            t = _type(definition)
            if t == "INDEX_FUTURE" or (t == "INDEX_OPTION" and getattr(definition, "index_id", INDEX) == INDEX):
                scale = INDEX_UNIT[t] * (engine._index_option_delta(inst) if t == "INDEX_OPTION" else 1.0)
                self.legs[inst] = [(stock, w * scale) for stock, w in ETF_HEDGE_WEIGHTS.items() if w * scale]
        positions = exchange.get_positions()
        self.stocks = {stock for stock, definition in engine.defs.items() if _type(definition) == "STOCK"}
        self.low = {stock: float(positions.get(stock, 0)) for stock in self.stocks}
        self.high = self.low.copy()
        for inst in self.legs.keys() & engine.defs.keys():
            if inst not in self.stocks:
                for stock, weight in self.legs[inst]:
                    value = positions.get(inst, 0) * weight
                    self.low[stock] = self.low.get(stock, 0.0) + value
                    self.high[stock] = self.high.get(stock, 0.0) + value
            orders = exchange.get_outstanding_orders(inst)
            for order in orders.values():
                self.reserve(inst, order.side, order.volume)
            for side in ("bid", "ask"):
                oid = engine._quotes.get((inst, side))
                if oid is not None and oid not in orders:
                    self.reserve(inst, side, engine._quote_left.get(oid, 0))

    # a leg's weight is signed (puts): buying a put moves the stock's value down, so it uses the low bound
    def room(self, inst, side, volume):
        for stock, weight in self.legs.get(inst, ()):
            sign = (1 if side == "bid" else -1) * (1 if weight > 0 else -1)
            bound = (self.high if sign > 0 else self.low).get(stock, 0.0)
            volume = min(volume, math.floor((HEDGED_LIMIT - sign * bound + 1e-9) / abs(weight)))
        return max(0, volume)

    def over_limit(self, inst, side):
        for stock, weight in self.legs.get(inst, ()):
            sign = (1 if side == "bid" else -1) * (1 if weight > 0 else -1)
            if sign * (self.high if sign > 0 else self.low).get(stock, 0.0) > HEDGED_LIMIT + 1e-9:
                return True
        return False

    def reserve(self, inst, side, volume):
        for stock, weight in self.legs.get(inst, ()):
            sign = (1 if side == "bid" else -1) * (1 if weight > 0 else -1)
            bounds = self.high if sign > 0 else self.low
            bounds[stock] = bounds.get(stock, 0.0) + sign * abs(weight) * volume


IOC_FENCE_NS = 5_000_000              # after an IOC's reply, wait this long for its fills to be applied
IOC_WATCH_NS = 500_000_000            # keep checking a released IOC this long for a late fill
IOC_FENCE_MAX_NS = 200_000_000        # the old fixed hold


class _TakerPending:
    """Track IOC fills and working orders for the explicitly guarded taker stocks.

    An IOC's unfilled remainder stays reserved until its outcome is known. The live insert call returns after
    the exchange has matched the IOC, and its own fills arrive on the same exec connection (logs19: of the
    1,890 partial or zero-fill IOCs held the full 200 ms, none got a later fill). So a replied IOC is resolved
    at the first execution-loop snapshot at least fence_ns after the reply: filled lots are in the positions,
    the rest is released. A fill that still arrives after release (watched for IOC_WATCH_NS) is logged and
    doubles the fence, up to the old deadline. An unanswered send (no reply) keeps the deadline."""

    def __init__(self, fence_ns=IOC_FENCE_NS):
        self.orders = []                 # (stock, side, requested, oid, deadline, replied_ns, sent_ns)
        self.fence_ns = fence_ns
        self.watch = []                  # (stock, oid, filled at release, watch until, release ns)
        self.resolution_ns = []          # send -> release: the reply + fence (fully filled: the reply), per IOC
        self.check_lag_ns = []           # release -> the next room check that applied it (when the taker next
        #                                  needed room: run20's "send->release" p50 146 ms measured this lag)
        self.snapshot_misses = 0         # execution-loop snapshots that timed out (room 0 for that check)
        self.late_fills = 0
        self.expired = 0

    def reserve(self, stock, side, volume, order_id, deadline, replied_ns=None, sent_ns=None):
        self.orders.append((stock, side, volume, order_id, deadline, replied_ns, sent_ns))

    def needs_trades(self):
        return bool(self.orders or self.watch)

    def _resolved(self, sent, released, now):
        if sent is not None:
            self.resolution_ns.append(max(0, released - sent))
            self.check_lag_ns.append(max(0, now - released))

    def bounds(self, positions, working, trades, now, log):
        totals = defaultdict(int)
        for stock, history in trades.items():
            for trade in history:
                totals[stock, trade.order_id] += trade.volume
        watch = []
        for stock, oid, filled, until, released in self.watch:
            if stock in trades and totals[stock, oid] > filled:
                self.late_fills += 1
                late = now - released + self.fence_ns
                self.fence_ns = min(2 * max(self.fence_ns, late), IOC_FENCE_MAX_NS)
                log("taker_ioc_late_fill", f"{stock} order {oid}: {totals[stock, oid] - filled} lots after release; "
                                           f"fence now {self.fence_ns / 1e6:.0f} ms")
            elif now < until:
                watch.append((stock, oid, filled, until, released))
        pending = []
        extra = defaultdict(int)
        for stock, side, requested, oid, deadline, replied, sent in self.orders:
            filled = totals[stock, oid]
            unfilled = max(0, requested - filled)
            if not unfilled:
                self._resolved(sent, now if replied is None else min(now, replied), now)
                continue
            if replied is not None and now >= replied + self.fence_ns:
                self._resolved(sent, replied + self.fence_ns, now)
                watch.append((stock, oid, filled, now + IOC_WATCH_NS, now))
                continue
            if now >= deadline:
                self.expired += 1
                log("taker_ioc_expired", f"{stock} {side} order {oid}; {unfilled} lots unconfirmed")
                continue
            pending.append((stock, side, requested, oid, deadline, replied, sent))
            seen = working[stock].get(oid)
            extra[stock, side] += max(0, unfilled - (seen.volume if seen and seen.side == side else 0))
        self.orders = pending
        self.watch = watch
        bounds = {}
        for stock, orders in working.items():
            pos = positions.get(stock, 0)
            low = pos - extra[stock, "ask"] - sum(o.volume for o in orders.values() if o.side == "ask")
            high = pos + extra[stock, "bid"] + sum(o.volume for o in orders.values() if o.side == "bid")
            bounds[stock] = (pos, low, high)
        return bounds


class _CountingDeque(deque):
    """The engine's send times; .total counts every append (the deque itself drops old entries)."""
    total = 0

    def append(self, x):
        self.total += 1
        super().append(x)


def _taker_book_mid(book):
    if book and book.bids and book.asks:
        bid, ask = book.bids[0].price, book.asks[0].price
        if 0 < bid <= ask and math.isfinite(ask):
            return (bid + ask) / 2
    return None


def _timestamp_ns(stamp):
    stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    return round(stamp.timestamp() * 1e9)


@dataclass
class Opp:
    module: str
    instrument: str
    side: str            # 'bid' = buy, 'ask' = sell
    price: float
    size: int
    edge: float          # per lot
    plans: list = field(default_factory=list)   # [[(instrument, ratio), ...], ...]
    kind: str = "take"
    group: bool = False  # single-leg plans in one delta group: split the hedge by capacity (see _assign_hedge)
    band: bool = False   # no per-fill hedge: the fill goes into the group delta, hedged by the band (see FVEngine)
    close_only: bool = False


class Ctx:
    """Per-tick view: books, positions, own orders, instrument definitions, time."""

    def __init__(self, exchange, defs, names, now):
        self.ex, self.defs, self.now = exchange, defs, now
        self.books = {n: exchange.get_last_price_book(n) for n in names}
        self.pos = exchange.get_positions()
        self.orders = {n: exchange.get_outstanding_orders(n) for n in names}

    def best(self, inst, side, exclude_own=False):
        """(price, volume) of the best level on 'side' ('bid'/'ask'), optionally without our own volume."""
        b = self.books.get(inst)
        if b is None:
            return None
        lv = b.bids if side == "bid" else b.asks
        own = {}
        if exclude_own:
            for o in self.orders.get(inst, {}).values():
                if o.side == side:
                    own[o.price] = own.get(o.price, 0) + o.volume
        for x in lv:
            v = x.volume - own.get(x.price, 0)
            if v > 0:
                return x.price, v
        return None

    def mid(self, inst, exclude_own=False):
        b, a = self.best(inst, "bid", exclude_own), self.best(inst, "ask", exclude_own)
        return (b[0] + a[0]) / 2 if b and a else None

    def tau(self, inst):
        """Years to expiry; expiries are naive datetimes in UTC (as optibook gives them)."""
        exp = self.defs[inst].expiry
        exp = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
        return (exp.timestamp() - self.now / 1e9) / (365 * 86400)

    def tick(self, inst):
        return self.defs[inst].tick_size


class _Done:
    def __init__(self, r):
        self.r = r

    def result(self):
        return self.r


class _SyncBatch:
    """Same interface as guard.SafeExchange.batch() for exchanges without one (the sim): each action
    runs at once; flush() does nothing."""

    def __init__(self, ex, on_action=None):
        self.ex, self.on_action = ex, on_action

    def _do(self, fn, inst, kw):
        r = fn(inst, **kw)
        if self.on_action:
            self.on_action()      # the action ran now: fills may have changed positions
        return _Done(r)

    def insert(self, inst, **kw):
        return self._do(self.ex.insert_order, inst, kw)

    def amend(self, inst, **kw):
        return self._do(self.ex.amend_order, inst, kw)

    def delete(self, inst, **kw):
        return self._do(self.ex.delete_order, inst, kw)

    def delete_orders(self, inst):
        return self._do(self.ex.delete_orders, inst, {})

    def flush(self):
        pass


def round_to_tick(price, tick, up):
    n = price / tick
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * tick, 2)


# =========================================================================================
# Modules
# =========================================================================================
class Module:
    name = "module"
    inputs = ()            # instruments whose books this module reads (set in setup)

    def setup(self, defs):
        pass

    def opportunities(self, ctx):
        return []


class DualArb(Module):
    """X_DUAL vs X: take the dual when it crosses X's opposite side by > min_edge, hedge in X 1:1."""
    name = "dual_arb"

    def __init__(self, min_edge=0.05):
        self.min_edge = min_edge

    def setup(self, defs):
        self.pairs = [(n[:-5], n) for n in defs if n.endswith("_DUAL") and n[:-5] in defs]
        self.inputs = [x for p in self.pairs for x in p]

    def opportunities(self, ctx):
        out = []
        for x, d in self.pairs:
            xb, xa, db, da = ctx.best(x, "bid"), ctx.best(x, "ask"), ctx.best(d, "bid"), ctx.best(d, "ask")
            if xb and da and xb[0] - da[0] > 0:
                out.append(Opp(self.name, d, "bid", da[0], min(da[1], xb[1]), xb[0] - da[0], [[(x, 1.0)]]))
            if db and xa and db[0] - xa[0] > 0:
                out.append(Opp(self.name, d, "ask", db[0], min(db[1], xa[1]), db[0] - xa[0], [[(x, 1.0)]]))
        return out


class DualMM(Module):
    """Passive quotes in X_DUAL around fair = mid of X, hedged in X (see dual_mm.py for the rules)."""
    name = "dual_mm"

    def __init__(self, min_edge=0.08, skew=0.003, size=10, fair_margin=0.01):
        self.min_edge, self.skew, self.size, self.margin = min_edge, skew, size, fair_margin

    def setup(self, defs):
        self.pairs = [(n[:-5], n) for n in defs if n.endswith("_DUAL") and n[:-5] in defs]
        self.inputs = [x for p in self.pairs for x in p]

    def opportunities(self, ctx):
        out = []
        for x, d in self.pairs:
            fair = ctx.mid(x)
            if fair is None:
                continue
            ob, oa = ctx.best(d, "bid", True), ctx.best(d, "ask", True)
            shift = self.skew * ctx.pos.get(d, 0)
            bid, ask = fair - self.min_edge - shift, fair + self.min_edge - shift
            t = ctx.tick(d)
            if ob:
                bid, ask = min(bid, ob[0] + t), max(ask, ob[0] + t)
            if oa:
                bid, ask = min(bid, oa[0] - t), max(ask, oa[0] - t)
            bid, ask = min(bid, fair - self.margin), max(ask, fair + self.margin)
            bid, ask = round_to_tick(bid, t, False), round_to_tick(ask, t, True)
            out.append(Opp(self.name, d, "bid", bid, self.size, fair - bid, [[(x, 1.0)]], "quote"))
            out.append(Opp(self.name, d, "ask", ask, self.size, ask - fair, [[(x, 1.0)]], "quote"))
        return out


class StockFutures(Module):
    """X_YYYYMM_F vs fair S*exp(r*tau); hedge ratio exp(r*tau) in the X group.
    Hedge legs (Opp.group): first another expiry of X that we hold the opposite way, if its price is at
    or better than its fair (calendar netting: frees capacity), then X / X_DUAL by price.
    split=True splits one hedge over both legs (size = room on both); off by default: on the 16-17h
    sim window it hedged more in the wider X_DUAL and cost ~600 (max_pos 30) to ~1300 (max_pos 100). Exits (trades that reduce the future position) need only
    exit_edge instead of min_edge, so capacity is freed as soon as the trade is ~free."""
    name = "stock_futures"

    def __init__(self, min_edge=0.10, exit_edge=0.0, calendar=True, split=False, util_exit=False):
        """util_exit: a trade that reduces the future position needs only
        min_edge * (1 - 2|p|/max_pos) (min_edge when nearly flat, 0 at half full, negative near the
        limit: pay a little to free capacity), capped at |p| so it never flips. Replaces exit_edge."""
        self.min_edge, self.exit_edge, self.calendar, self.split = min_edge, exit_edge, calendar, split
        self.util_exit = util_exit
        if util_exit:
            self.exit_edge = None

    def setup(self, defs):
        self.futs = [(n, defs[n].base_instrument_id) for n in defs
                     if _type(defs[n]) == "STOCK_FUTURE" and defs[n].base_instrument_id in defs]
        self.hedges = {b: [h for h in (b, b + "_DUAL") if h in defs] for _, b in self.futs}
        self.inputs = sorted({f for f, _ in self.futs} | {h for hs in self.hedges.values() for h in hs})

    def opportunities(self, ctx):
        out = []
        for f, base in self.futs:
            g = math.exp(R * ctx.tau(f))
            s_mid = ctx.mid(base)
            fb, fa = ctx.best(f, "bid"), ctx.best(f, "ask")
            for side, mine, hs, sgn in (("bid", fa, "bid", 1), ("ask", fb, "ask", -1)):
                # buying the future -> sell stock at its bid; selling the future -> buy stock at its ask
                legs = sorted((x for x in ((h, ctx.best(h, hs)) for h in self.hedges[base]) if x[1]),
                              key=lambda x: -sgn * x[1][0])
                if not mine or not legs:
                    continue
                edge = sgn * (legs[0][1][0] * g - mine[0])
                if edge <= 0:
                    continue
                plans = []
                if s_mid is not None and self.calendar:   # calendar netting: other expiries held the opposite way
                    for f2, b2 in self.futs:
                        if b2 != base or f2 == f or sgn * ctx.pos.get(f2, 0) <= 0:
                            continue
                        q2 = ctx.best(f2, hs)
                        g2 = math.exp(R * ctx.tau(f2))
                        if q2 and sgn * (q2[0] - s_mid * g2) >= 0:
                            plans.append([(f2, g / g2)])
                plans += [[(h, g)] for h, _ in legs]
                vol = sum(q[1] for _, q in legs) / g
                if not self.split:
                    vol = legs[0][1][1] / g
                out.append(Opp(self.name, f, side, mine[0], min(mine[1], int(vol)), edge, plans, group=self.split))
        return out


def _index_weights(defs):
    for d in defs.values():
        if getattr(d, "index_constituents", None):
            return {k: v / (d.index_divisor or 1000.0) for k, v in d.index_constituents.items()}
    return {}


class EtfFutures(Module):
    """OB5X_ETF vs fair = cash + mult * X, X from an index future (F*exp(-r*tau)).
    Hedge with index futures (ratio mult*exp(-r*tau) per ETF), otherwise with the stocks."""
    name = "etf_futures"

    def __init__(self, min_edge=0.05):
        self.min_edge = min_edge

    def setup(self, defs):
        self.etf = next((n for n in defs if _type(defs[n]) == "INDEX_TRACKING_ETF"), None)
        self.futs = sorted(n for n in defs if _type(defs[n]) == "INDEX_FUTURE")
        self.w = {k: v for k, v in _index_weights(defs).items() if k in defs}
        if self.etf:
            self.cash, self.mult = defs[self.etf].etf_cash_comp, defs[self.etf].etf_multiplier
        self.inputs = ([self.etf] if self.etf else []) + self.futs

    def opportunities(self, ctx):
        if not self.etf or not self.futs:
            return []
        out = []
        eb, ea = ctx.best(self.etf, "bid"), ctx.best(self.etf, "ask")
        for side, mine, hedge_side, sgn in (("bid", ea, "bid", 1), ("ask", eb, "ask", -1)):
            if not mine:
                continue
            # buying the ETF -> sell futures at their bids; selling the ETF -> buy futures at their asks
            cands = []
            for f in self.futs:
                q = ctx.best(f, hedge_side)
                if q:
                    disc = math.exp(-R * ctx.tau(f))
                    cands.append((self.cash + self.mult * q[0] * disc, f, self.mult * disc, q[1]))
            if not cands:
                continue
            cands.sort(key=lambda c: -sgn * c[0])
            fair, _, ratio, fvol = cands[0]
            edge = sgn * (fair - mine[0])
            if edge <= 0:
                continue
            plans = [[(f, r)] for _, f, r, _ in cands]
            if self.w:
                plans.append([(s, self.mult * w) for s, w in self.w.items()])
            out.append(Opp(self.name, self.etf, side, mine[0], min(mine[1], int(fvol / ratio)), edge, plans))
        return out


class IndexBasket(Module):
    """OB5X futures vs fair = exp(r*tau) * sum(w_i * S_i); hedge in the constituents."""
    name = "index_basket"

    def __init__(self, min_edge=0.20):
        self.min_edge = min_edge

    def setup(self, defs):
        self.w = {k: v for k, v in _index_weights(defs).items() if k in defs}
        self.futs = sorted(n for n in defs if _type(defs[n]) == "INDEX_FUTURE") if self.w else []
        self.inputs = self.futs + sorted(self.w)

    def opportunities(self, ctx):
        out = []
        for f in self.futs:
            g = math.exp(R * ctx.tau(f))
            for side, hedge_side, sgn in (("bid", "bid", 1), ("ask", "ask", -1)):
                mine = ctx.best(f, "ask" if side == "bid" else "bid")
                legs = {s: ctx.best(s, hedge_side) for s in self.w}
                if not mine or not all(legs.values()):
                    continue
                fair = g * sum(w * legs[s][0] for s, w in self.w.items())
                edge = sgn * (fair - mine[0])
                if edge <= 0:
                    continue
                size = min([mine[1]] + [int(legs[s][1] / (g * w)) for s, w in self.w.items()])
                out.append(Opp(self.name, f, side, mine[0], size, edge, [[(s, g * w) for s, w in self.w.items()]]))
        return out


class PutCallParity(Module):
    """C - P = S - K*exp(-r*tau). Take the call, hedge with the put (opposite side, 1:1) and the underlying
    (the stock; for OB5X an index future with ratio exp(-r*tau))."""
    name = "pcp"

    def __init__(self, min_edge=0.20):
        self.min_edge = min_edge

    def setup(self, defs):
        calls = [n for n in defs if _type(defs[n]) in ("STOCK_OPTION", "INDEX_OPTION")
                 and getattr(defs[n].option_kind, "name", defs[n].option_kind) == "CALL"]
        self.pairs = []
        for c in calls:
            p = c[:-1] + "P"
            if p not in defs:
                continue
            d = defs[c]
            if _type(d) == "STOCK_OPTION":
                und = d.base_instrument_id if d.base_instrument_id in defs else None
            else:   # index option: hedge with the index future of the same expiry, else the nearest
                futs = sorted(n for n in defs if _type(defs[n]) == "INDEX_FUTURE")
                same = [f for f in futs if defs[f].expiry == d.expiry]
                und = (same or futs or [None])[0]
            if und:
                self.pairs.append((c, p, und, d.strike))
        self.inputs = sorted({x for c, p, u, _ in self.pairs for x in (c, p, u)})

    def opportunities(self, ctx):
        out = []
        for c, p, und, k in self.pairs:
            disc = math.exp(-R * ctx.tau(c))
            is_fut = _type(ctx.defs[und]) == "INDEX_FUTURE"
            u_ratio = math.exp(-R * ctx.tau(und)) if is_fut else 1.0   # lots of 'und' per unit of S
            ca, cb, pa, pb = ctx.best(c, "ask"), ctx.best(c, "bid"), ctx.best(p, "ask"), ctx.best(p, "bid")
            ua, ub = ctx.best(und, "ask"), ctx.best(und, "bid")
            # synthetic long cheap: buy C, sell P, sell S
            if ca and pb and ub:
                s = ub[0] * u_ratio
                edge = (s - k * disc) - (ca[0] - pb[0])
                if edge > 0:
                    out.append(Opp(self.name, c, "bid", ca[0], min(ca[1], pb[1], int(ub[1] / u_ratio)), edge,
                                   [[(p, 1.0), (und, u_ratio)]]))
            # synthetic long rich: sell C, buy P, buy S
            if cb and pa and ua:
                s = ua[0] * u_ratio
                edge = (cb[0] - pa[0]) - (s - k * disc)
                if edge > 0:
                    out.append(Opp(self.name, c, "ask", cb[0], min(cb[1], pa[1], int(ua[1] / u_ratio)), edge,
                                   [[(p, 1.0), (und, u_ratio)]]))
        return out


class StockReversion(Module):
    """Take stock price dislocations and work exits against actual filled inventory."""
    name = "stock_reversion"

    def __init__(self, instruments=("PLTR", "UBER", "RDDT"), size=50, min_edge=0.12, exit_edge=0.08):
        if not (type(size) is int and 0 < size < 100 and math.isfinite(min_edge) and min_edge > 0
                and math.isfinite(exit_edge) and exit_edge > 0):
            raise ValueError("stock_reversion requires a size from 1 to 99 and positive finite edges")
        self.names = instruments.split(",") if isinstance(instruments, str) else instruments
        self.size, self.min_edge, self.exit_edge = size, min_edge, exit_edge
        self.reference = {}
        self.inventory = {}

    def setup(self, defs):
        paired = {getattr(d, "base_instrument_id", None) for d in defs.values()
                  if _type(d) in ("STOCK_FUTURE", "STOCK_OPTION")}
        self.inputs = [n for n in self.names if n in defs and _type(defs[n]) == "STOCK"
                       and n not in paired and not n.endswith("_DUAL") and n + "_DUAL" not in defs]

    def record_fill(self, inst, lots, price):
        previous, cost = self.inventory.get(inst, (0, price))
        remaining = previous + lots
        if not remaining:
            self.inventory.pop(inst, None)
        else:
            if previous * remaining <= 0:
                cost = price
            elif previous * lots > 0:
                cost = (abs(previous) * cost + abs(lots) * price) / abs(remaining)
            self.inventory[inst] = remaining, cost

    def _orders(self, ctx, inst, fair):
        bid, ask = ctx.best(inst, "bid", True), ctx.best(inst, "ask", True)
        if not bid or not ask or not 0 < bid[0] < ask[0] or getattr(ctx.defs[inst], "paused", False):
            return []
        pos = ctx.pos.get(inst, 0)
        tick = ctx.tick(inst)
        bounds = getattr(ctx.defs[inst], "price_limit", None)
        cost_pos, cost = self.inventory.get(inst, (0, fair))
        if cost_pos != pos:
            cost = fair
        out = []
        for side, sign, touch in (("bid", 1, ask), ("ask", -1, bid)):
            price, depth = touch
            if sign * pos < 0:
                target = cost - sign * self.exit_edge
                if sign * (fair - cost) >= 2 * self.min_edge:
                    target = fair  # reduce risk if the reference has moved against the entry
                size = min(abs(pos), self.size)
                if sign * (target - price) >= -1e-9:
                    out.append(Opp(self.name, inst, side, price, min(size, depth),
                                   max(self.exit_edge, sign * (cost - price)), close_only=True))
                else:
                    target = round_to_tick(target, tick, side == "ask")
                    if target > 0 and (bounds is None or bounds.min <= target <= bounds.max):
                        out.append(Opp(self.name, inst, side, target, size, self.exit_edge,
                                       kind="quote", close_only=True))
            elif not pos:
                edge = sign * (fair - price)
                if edge >= self.min_edge:
                    out.append(Opp(self.name, inst, side, price, min(self.size, depth), edge))
                else:
                    same_side = bid[0] if side == "bid" else ask[0]
                    quote = round_to_tick(same_side + sign * tick, tick, side == "ask")
                    edge = sign * (fair - quote)
                    if (edge >= self.min_edge and sign * (price - quote) >= tick - 1e-9 and quote > 0
                            and (bounds is None or bounds.min <= quote <= bounds.max)):
                        out.append(Opp(self.name, inst, side, quote, max(1, self.size // 2), edge, kind="quote"))
        return out

    def opportunities(self, ctx):
        out = []
        for inst in self.inputs:
            if not ctx.pos.get(inst, 0):
                self.inventory.pop(inst, None)
            mid = ctx.mid(inst, True)
            stamp = getattr(ctx.books.get(inst), "timestamp", None)
            if mid is None or stamp is None:
                continue
            stamp = _timestamp_ns(stamp)
            if not -1_000 <= ctx.now - stamp <= 1_000_000_000:
                continue
            previous, fair, ready = self.reference.get(inst, (stamp, mid, stamp + 250_000_000))
            if stamp - previous > 2_000_000_000:
                previous, fair, ready = stamp, mid, stamp + 250_000_000
            if stamp >= ready:
                out.extend(self._orders(ctx, inst, fair))
            if stamp > previous:
                # Evaluate the new quotes against the pre-update reference, then adjust the reference.
                weight = -math.expm1(-(stamp - previous) / 500_000_000)
                self.reference[inst] = stamp, fair + weight * (mid - fair), ready
            else:
                self.reference[inst] = previous, fair, ready
        return out

    def recheck(self, opportunity, exchange, defs, now):
        inst = opportunity.instrument
        ctx = Ctx(exchange, defs, [inst], now)
        # Recover the pre-update reference from the original entry price and edge.
        sign = 1 if opportunity.side == "bid" else -1
        fair = (self.reference[inst][1] if opportunity.close_only
                else opportunity.price + sign * opportunity.edge)
        refreshed = next((o for o in self._orders(ctx, inst, fair) if o.kind == "take"
                          and o.side == opportunity.side and o.close_only == opportunity.close_only), None)
        if refreshed and sign * (opportunity.price - refreshed.price) >= -1e-9:
            return refreshed
        return None


class SmallMM(Module):
    """Unhedged small-size quotes around the mid (others' book), skewed by position."""
    name = "small_mm"

    def __init__(self, instruments=("MU", "PLTR", "RDDT", "SNDK", "UBER"), min_edge=0.05, skew=0.002, size=2):
        self.names, self.min_edge, self.skew, self.size = instruments, min_edge, skew, size

    def setup(self, defs):
        self.inputs = [n for n in self.names if n in defs]

    def opportunities(self, ctx):
        out = []
        for n in self.inputs:
            ob, oa = ctx.best(n, "bid", True), ctx.best(n, "ask", True)
            if not ob or not oa:
                continue
            fair, t = (ob[0] + oa[0]) / 2, ctx.tick(n)
            shift = self.skew * ctx.pos.get(n, 0)
            bid = min(fair - self.min_edge - shift, ob[0] + t, oa[0] - t, fair - t)
            ask = max(fair + self.min_edge - shift, oa[0] - t, ob[0] + t, fair + t)
            bid, ask = round_to_tick(bid, t, False), round_to_tick(ask, t, True)
            out.append(Opp(self.name, n, "bid", bid, self.size, fair - bid, [], "quote"))
            out.append(Opp(self.name, n, "ask", ask, self.size, ask - fair, [], "quote"))
        return out


# =========================================================================================
# Fair value from the bots' quote pairs
# =========================================================================================
BOT_SIZES = {s: (500, 625, 200) for s in ("ASML", "AAPL", "NVDA", "SAP", "TSLA")}   # limit-order bot sizes
BOT_SIZES.update({s: (200, 625, 300) for s in ("MU", "PLTR", "RDDT", "SNDK", "UBER")})   # comp2 / comp3
NOISY_BOT = 625     # its quotes sit ~0.1 off the other bots' fair and revert (experiments/ioc_features.py, comp3)
                                                    # per stock (comp exchange 27 Nov, comp2 3 Dec)


class BookBots:
    """The near-fair bots' latest quote prices per stock, from what the live client gives: aggregated price levels
    and public trade ticks (optibook's Exchange subscribes to price books only; poll_new_orders is always empty).

    Per update (one stock, its book and the trade ticks since the last update): every level whose volume rose
    gets a resting rise r. A new order of size v that swept part of the other side rests as r = v - traded, so the
    level's original size is r or r + (volume of the ticks whose aggressor was that side), plus, when several events
    coalesce into one update, the lots others took from that level since. Classified:
      r or r + traded in near sizes -> that bot now quotes this side at this price (two near sizes at once:
      their sum); r + traded == noisy (625) -> the noisy bot rested there (logged as 'src', never used for fair).
    Anything else (other teams' orders, IOC fills, partial fills, cancels) leaves the bot prices alone, so a near
    bot swept away by a 625 arrival keeps its last price, like the order-level fair did.
    A near bot's new quote that is filled in full on arrival (it requoted into an off-fair order) never shows as a
    level; the ticks show it (aggressor volume == its size, 99.9% on comp3) but not its price (worst trade price
    or other side +- width: 0.05-0.10 off), so its last visible price stays. This is the only gap to the
    order-level fair (comp3 recorded books: |error| p90 0.025, > 0.02 in 19% of updates); dropping that side
    instead (fair from the other bot) is worse (p90 0.0475, recall 86%).
    Cold start: per side and near size, the level nearest the inside whose volume equals that size.
    comp3 validation vs the order-level fair: experiments/agg_detect.py."""

    def __init__(self, near, noisy=NOISY_BOT):
        self.near = {s: tuple(v) for s, v in near.items()}    # stock -> near-fair bot sizes
        self.noisy = noisy
        self.prev = {}        # stock -> ({price: volume} bids, {price: volume} asks)
        self.px = {}          # (stock, size, side) -> price
        self.noisy_at = {}    # (stock, side, price) -> ns the noisy bot's order last rested there
        self.rise_ns = {}     # (stock, side, price) -> ns of the level's last volume rise (quote age)

    def update(self, stock, book, ticks, now):
        cur = ({round(lv.price, 6): lv.volume for lv in book.bids},       # raw floats live (e.g. 35.910000000000004)
               {round(lv.price, 6): lv.volume for lv in book.asks}) if book is not None else ({}, {})
        prev = self.prev.get(stock)
        self.prev[stock] = cur
        sizes = self.near[stock]
        if prev is None:
            for k, side in enumerate(("bid", "ask")):
                levels = sorted(cur[k], reverse=(side == "bid"))
                for v in sizes:
                    p = next((p for p in levels if cur[k][p] == v), None)
                    if p is not None:
                        self.px[(stock, v, side)] = p
                for p in levels:
                    self.rise_ns[(stock, side, p)] = now
            return
        traded = {"bid": 0, "ask": 0}
        passive = {}                                    # (resting side, price) -> lots taken from that level
        for t in ticks:
            if t.aggressor_side in traded:
                traded[t.aggressor_side] += t.volume
                k = ("ask" if t.aggressor_side == "bid" else "bid", round(t.price, 6))
                passive[k] = passive.get(k, 0) + t.volume
        for k, side in enumerate(("bid", "ask")):
            c, p0 = cur[k], prev[k]
            for p in [p for p in p0 if p not in c]:
                self.rise_ns.pop((stock, side, p), None)
                self.noisy_at.pop((stock, side, p), None)
            tr = traded[side]
            for p, v in c.items():
                r = v - p0.get(p, 0)
                if r <= 0:
                    continue
                self.rise_ns[(stock, side, p)] = now
                pf = passive.get((side, p), 0)       # coalesced updates: the new order was partly hit already
                cands = {r, r + tr, r + pf, r + tr + pf}
                hit = [s for s in sizes if s in cands]
                if not hit and len(sizes) == 2 and r == sizes[0] + sizes[1]:
                    hit = list(sizes)
                for s in hit:
                    self.px[(stock, s, side)] = p
                if not hit and self.noisy in cands:
                    self.noisy_at[(stock, side, p)] = now

    def fair(self, stock):
        """Mean of the near bots' pair mids (None until one bot's bid and ask are both known)."""
        mids = [(self.px[(stock, v, "bid")] + self.px[(stock, v, "ask")]) / 2 for v in self.near.get(stock, ())
                if (stock, v, "bid") in self.px and (stock, v, "ask") in self.px]
        return sum(mids) / len(mids) if mids else None

    def age_ms(self, stock, side, price, now):
        t = self.rise_ns.get((stock, side, round(price, 6)))
        return None if t is None else (now - t) / 1e6

    def src(self, stock, side, price):
        """'625' if the noisy bot's order was seen resting at this level, else 'other'."""
        return "625" if (stock, side, round(price, 6)) in self.noisy_at else "other"


class FairValue:
    """fair(X) = mean of the latest bid/ask pair mids of X's limit-order bots other than the 625-lot one.
    source='books' (default; all the live client gives): the near bots' prices are inferred from the aggregated
    book and trade ticks (BookBots). source='orders': recognised by size in the public per-order feed
    (exchange._i.poll_new_orders: empty live, the sim gives it only with order_feed=True), and drop_625=False
    takes the median of all bots. The book mid until the bots are known.
    X_DUAL -> fair(X); futures on X -> fair(X) * exp(r * tau).
    OB5X: index X = sum(w_i * fair(S_i)) (w = weight / divisor); ETF -> cash + mult * X; index future -> X * exp(r tau).
    Comp 27 Nov: predicts the fair 5 s ahead better than the bots' BBO mid (mean error 0.061 vs 0.071).
    Comp2: the ETF / OB5X futures makers quote around this X plus their own mean-reverting noise
    (ETF: sd 0.14, autocorrelation 0.6 at 10 s, 0.14 at 60 s)."""

    def __init__(self, sizes=None, idx_offset_hl=None, idx_inv_skew=None, drop_625=True, source="books"):
        """idx_offset_hl: half-life (s) of an EWMA of (index makers' pair mid - stock-based fair), added to the
        ETF / index future quoting fair (__call__ with quote=True): None = stock-based only; 0 = the makers' pair mid.
        Comp2: the ETF offset is a constant ~-0.09 plus noise that decorrelates in ~20 s; the futures' offset
        drifts for hours (03: +0.15 at 04:00 -> -0.8 at 15:00; autocorrelation 0.71 at 30 min).
        idx_inv_skew: (own, others) quote shift per lot of the index futures makers' inventory (100/150-lot
        orders, reconstructed from the feed: own expiry, the other expiries). The offset becomes
        EWMA(raw offset - skew) + skew now, so a maker fill moves the fair at once; the unknown starting
        inventory ends up in the EWMA. Comp2 (fit before 10:00): -0.067 / -0.046 per 100 lots; the makers'
        offset 5 s ahead is predicted 13% better after 10:00 (mean error 0.138 -> 0.120). None = off.
        (No such relationship in the ASML futures: R^2 ~0.1, unstable signs.)"""
        self.drop_625 = drop_625     # stock fair = bots_fair (mean of the non-625 bots), else the median of all bots
        self.source = source
        self.bb = None               # BookBots (source='books'), built in setup
        self._seen_book = {}         # stock -> the last book object fed to BookBots
        self.inv_skew = None if idx_inv_skew is None else tuple(idx_inv_skew)
        self.maker_inv = defaultdict(float)   # index future -> makers' signed fills since we started
        self._mk = {}                         # maker order id -> (instrument, side, remaining)
        self.sizes = BOT_SIZES if sizes is None else sizes
        self.last = {}      # (X, size, side) -> latest price
        self.w = {}         # index weights per unit (weight / divisor)
        self._cache = {}    # per pass: stock -> fair, INDEX -> X
        self.offset_hl = idx_offset_hl
        self.off = {}       # index instrument -> (offset, last update ns)
        self.track_ages = set()
        self.resting = {}   # stock -> {order id: (first seen ns, side, price)} of resting limit orders (quote ages)

    def setup(self, defs, stocks, weights=None, ages=()):
        """stocks: the stocks whose fair is needed (only their feeds are polled).
        weights: raw OB5X weights (as get_instruments gives them, e.g. ASML 933.3) overriding defs.
        ages: stocks whose resting limit orders are tracked (quote_age_ms)."""
        self.sizes = {s: v for s, v in self.sizes.items() if s in stocks}
        if self.source == "books":
            self.bb = BookBots({s: tuple(v for v in sz if v != NOISY_BOT) for s, sz in self.sizes.items()})
        self.track_ages = set(ages) & set(self.sizes)
        self.resting = {s: {} for s in self.track_ages}
        if self.offset_hl is not None and INDEX in stocks:   # index makers: ETF 500/750, futures 100/150
            for n, d in defs.items():
                if _type(d) == "INDEX_TRACKING_ETF":
                    self.sizes[n] = (500, 750)
                elif _type(d) == "INDEX_FUTURE":
                    self.sizes[n] = (100, 150)
        idx = next((d for d in defs.values() if getattr(d, "index_constituents", None)), None)
        self.w = _index_weights(defs)
        if weights and idx is not None:
            self.w = {k: v / (idx.index_divisor or 1000.0) for k, v in weights.items()}
        etf = next((d for d in defs.values() if _type(d) == "INDEX_TRACKING_ETF"), None)
        self.cash, self.mult = (etf.etf_cash_comp, etf.etf_multiplier) if etf else (0.0, 1.0)

    def update(self, exchange, now=None):
        """Return False if a transient live-client collision prevents a complete pass."""
        self._cache = {}
        if self.bb is not None:
            for x in self.bb.near:
                for _ in range(3):
                    try:
                        ticks = exchange.poll_new_trade_ticks(x)
                    except RuntimeError as exc:
                        if str(exc) != "deque mutated during iteration":
                            raise
                        # The client commits the poll cursor only after copying the deque.
                    else:
                        break
                else:
                    return False
                book = exchange.get_last_price_book(x)
                if book is not self._seen_book.get(x) or ticks:
                    self._seen_book[x] = book
                    self.bb.update(x, book, ticks, now if now is not None else time.time_ns())
            return True
        feed = getattr(exchange, "_i", None)
        if feed is None or not hasattr(feed, "poll_new_orders"):
            return True
        for x, sizes in self.sizes.items():
            track = self.inv_skew is not None and sizes == (100, 150)     # index futures makers
            rest = self.resting.get(x)
            for o in feed.poll_new_orders(x):
                if rest is not None and o.order_type == "limit":
                    if o.action == "new" and o.volume > 0:
                        ts = getattr(o, "timestamp", None)
                        rest[o.order_id] = (int(ts.timestamp() * 1e9) if ts is not None else time.time_ns(),
                                            o.side, o.price)
                    elif o.action in ("fill", "cancelled") or o.volume <= 0:
                        rest.pop(o.order_id, None)
                if o.action == "new" and o.order_type == "limit" and o.volume in sizes:
                    self.last[(x, o.volume, o.side)] = o.price
                    if track:
                        self._mk[o.order_id] = (x, o.side, o.volume)
                elif track and o.order_id in self._mk:
                    inst, side, rem = self._mk[o.order_id]
                    if o.action in ("partialFill", "fill") and rem > o.volume:
                        self.maker_inv[inst] += (rem - o.volume) * (1 if side == "bid" else -1)
                    if o.action in ("fill", "cancelled") or o.volume <= 0:
                        del self._mk[o.order_id]
                    else:
                        self._mk[o.order_id] = (inst, side, o.volume)
        return True

    def inv_shift(self, iid):
        """Predicted makers' quote shift from their inventory (0 without idx_inv_skew or for the ETF)."""
        if self.inv_skew is None or self.sizes.get(iid) != (100, 150):
            return 0.0
        own = self.maker_inv[iid]
        return self.inv_skew[0] * own + self.inv_skew[1] * (sum(self.maker_inv.values()) - own)

    def stock(self, x, ctx):
        if x in self._cache:
            return self._cache[x]
        mids = [(self.last[(x, v, "bid")] + self.last[(x, v, "ask")]) / 2 for v in self.sizes.get(x, ())
                if (x, v, "bid") in self.last and (x, v, "ask") in self.last]
        bf = self.bots_fair(x) if self.drop_625 else None
        f = self._cache[x] = bf if bf is not None else statistics.median(mids) if mids else ctx.mid(x)
        return f

    def bots_fair(self, x):
        """Mean of the latest pair mids of x's bots other than the 625-lot one (None until one pair is seen)."""
        if self.bb is not None:
            return self.bb.fair(x)
        mids = [(self.last[(x, v, "bid")] + self.last[(x, v, "ask")]) / 2 for v in self.sizes.get(x, ())
                if v != NOISY_BOT and (x, v, "bid") in self.last and (x, v, "ask") in self.last]
        return sum(mids) / len(mids) if mids else None

    def quote_age_ms(self, x, side, price, now):
        """Age of the oldest resting order at (side, price) in x (the head of that level), None if unknown.
        source='books': time since that level's volume last rose."""
        if self.bb is not None:
            return self.bb.age_ms(x, side, price, now)
        ts = [t for t, sd, px in self.resting.get(x, {}).values() if sd == side and abs(px - price) < 1e-9]
        return (now - min(ts)) / 1e6 if ts else None

    def index(self, ctx):
        if INDEX not in self._cache:
            parts = [self.stock(s, ctx) for s in self.w]
            self._cache[INDEX] = None if not parts or None in parts else sum(
                w * p for w, p in zip(self.w.values(), parts))
        return self._cache[INDEX]

    def maker_mid(self, iid):
        """Median of the index makers' latest pair mids (polled only when offset_hl is set), else None."""
        mids = [(self.last[(iid, v, "bid")] + self.last[(iid, v, "ask")]) / 2 for v in self.sizes.get(iid, ())
                if (iid, v, "bid") in self.last and (iid, v, "ask") in self.last]
        return statistics.median(mids) if mids else None

    def _offset(self, iid, base, ctx):
        """EWMA (half-life offset_hl) of the makers' pair mid minus the stock-based fair; updated at most once per pass."""
        key = ("off", iid)
        if key in self._cache:
            return self._cache[key]
        mm = self.maker_mid(iid)
        off, t0 = self.off.get(iid, (None, None))
        shift = self.inv_shift(iid)
        if mm is not None:
            raw = mm - base - shift              # the EWMA tracks what inventory does not explain
            if off is None or self.offset_hl <= 0:
                off = raw
            else:
                a = 1.0 - 0.5 ** (max(0, ctx.now - t0) / 1e9 / self.offset_hl)
                off += a * (raw - off)
            self.off[iid] = (off, ctx.now)
        self._cache[key] = (off or 0.0) + shift
        return self._cache[key]

    def __call__(self, iid, ctx, quote=False):
        """quote=True: the quoting fair (index instruments + the makers' offset, idx_mm only); otherwise
        the stock-based fair (taking modules and their accounting see any real gap to the makers)."""
        d = ctx.defs[iid]
        t = _type(d)
        if t == "STOCK_FUTURE":
            s = self.stock(d.base_instrument_id, ctx)
            return None if s is None else s * math.exp(R * ctx.tau(iid))
        if t in ("INDEX_TRACKING_ETF", "INDEX_FUTURE"):
            x = self.index(ctx)
            if x is None:
                return None
            base = self.cash + self.mult * x if t == "INDEX_TRACKING_ETF" else x * math.exp(R * ctx.tau(iid))
            return base if self.offset_hl is None or not quote else base + self._offset(iid, base, ctx)
        if iid.endswith("_DUAL"):
            return self.stock(iid[:-5], ctx)
        return self.stock(iid, ctx)


class _CompMM(Module):
    """Passive quotes, competitor-relative: ask = best other ask - tick, but never closer to fair than
    floor[inst] (and never through fair); bid symmetric. Fills are not hedged one by one: they go into
    the group delta, which the engine's band hedges. floor[inst] is fixed or set by the engine's bandit.
    skew: all quotes move by skew * group delta * delta per lot (long -> asks more aggressive, bids less),
    so the taker flow rebalances the group.
    A resting quote is kept (moving it costs a delete + an insert: optibook's amend changes only the volume)
    until the reference (fair - skew) has moved >= half a tick since it was placed, or a competitor is at
    or better than its price.
    Time at best is accumulated per (inst, side, UTC hour) in best_ns, total time per hour in elapsed_ns."""

    requote_ticks = 0.5               # keep a resting quote until its reference moved this many ticks

    def __init__(self, size, requote, skew):
        self.size, self.requote, self.skew = size, requote, skew
        self.floor = {}
        self._set_ref = {}             # (inst, side) -> reference price when the quote was placed
        self.best_ns = defaultdict(int)
        self.elapsed_ns = defaultdict(int)
        self._last_ns = None

    def _account(self, ctx):
        """Time-weighted 'our quote is the best price' since the previous pass."""
        if self._last_ns is not None:
            dt = ctx.now - self._last_ns
            hour = (ctx.now // 3_600_000_000_000) % 24
            self.elapsed_ns[hour] += dt
            for inst in self.insts:
                for o in ctx.orders.get(inst, {}).values():
                    top = ctx.best(inst, o.side)
                    if top and abs(top[0] - o.price) < 1e-9:
                        self.best_ns[(inst, o.side, hour)] += dt
        self._last_ns = ctx.now

    def _track(self, ctx, inst, side, fair, cur, other):
        """Competitor-relative target price for one side."""
        t = ctx.tick(inst)
        sgn = 1 if side == "ask" else -1
        ref = fair - self.skew * ctx.gdelta(inst) * ctx.w(inst)
        if side == "ask":
            fl = max(round_to_tick(ref + self.floor[inst], t, True), round_to_tick(fair, t, True))
            target = fl if other is None else max(fl, round_to_tick(other[0] - t, t, True))
        else:
            fl = min(round_to_tick(ref - self.floor[inst], t, False), round_to_tick(fair, t, False))
            target = fl if other is None else min(fl, round_to_tick(other[0] + t, t, False))
        if cur is not None and abs(cur.price - target) > 1e-9:
            ref0 = self._set_ref.get((inst, side))
            improved_on = other is not None and sgn * (other[0] - cur.price) < 1e-9   # at or better than ours
            if ref0 is not None and abs(ref - ref0) < self.requote_ticks * t and not improved_on:
                return cur.price
        if cur is None or abs(cur.price - target) > 1e-9:
            self._set_ref[(inst, side)] = ref
        return target

    def opportunities(self, ctx):
        self._account(ctx)
        out = []
        for inst in self.insts:
            fair = ctx.fv(inst)
            if fair is None:
                continue
            mine = {o.side: o for o in ctx.orders.get(inst, {}).values()}
            for side, sgn in (("bid", -1), ("ask", 1)):
                other = ctx.best(inst, side, exclude_own=True)
                px = self._price(ctx, inst, side, fair, mine.get(side), other)
                out.append(Opp(self.name, inst, side, px, self.size, sgn * (px - fair), [], "quote", band=True))
        return out

    def _price(self, ctx, inst, side, fair, cur, other):
        return self._track(ctx, inst, side, fair, cur, other)


class FutMM(_CompMM):
    """Passive quotes in each future on X and in X_DUAL, around fair = FairValue, size 50.
    track=False (the 27 Nov version): ask = max(fair + min_edge, best other ask - tick), bid symmetric; a
    quote is kept until fair moves more than `requote` from where it was set or it is no longer the best
    price (so it does not step back when a competitor does).
    track=True: competitor-relative (see _CompMM), floors min_edge (futures) and dual_edge (X_DUAL).
    Target: the uninformed 50-lot IOC taker (~54/min per expiry, ~58/min in X_DUAL; ~38% would trade at
    fair+0.2, ~32% at fair+0.5, zero markout)."""
    name = "fut_mm"
    group_kind = "stock"

    def __init__(self, base="ASML", min_edge=0.10, size=50, requote=0.03, track=False, dual_edge=None, skew=0.0):
        """base: one stock or several, comma-separated ("ASML,SAP": SAP has no futures, so SAP_DUAL only)."""
        super().__init__(size, requote, skew)
        self.bases = [b for b in base.split(",") if b] if isinstance(base, str) else list(base)
        self.base, self.min_edge, self.track = self.bases[0], min_edge, track
        self.dual_edge = min_edge if dual_edge is None else dual_edge
        self._set_fair = {}            # (inst, side) -> fair when the quote was set (track=False)

    def setup(self, defs):
        self.insts = []
        for b in self.bases:
            self.insts += sorted(n for n in defs if _type(defs[n]) == "STOCK_FUTURE" and defs[n].base_instrument_id == b)
            self.insts += [b + "_DUAL"] if b + "_DUAL" in defs else []
        self.inputs = self.insts + [b for b in self.bases if b in defs]
        self.floor = {i: self.dual_edge if i.endswith("_DUAL") else self.min_edge for i in self.insts}

    def _price(self, ctx, inst, side, fair, cur, other):
        if self.track:
            return self._track(ctx, inst, side, fair, cur, other)
        t = ctx.tick(inst)
        f0 = self._set_fair.get((inst, side))
        if cur is not None and f0 is not None and abs(fair - f0) <= self.requote:
            still_best = other is None or (cur.price <= other[0] + 1e-9 if side == "ask"
                                           else cur.price >= other[0] - 1e-9)
            if still_best:
                return cur.price
        e = self.floor[inst]
        if side == "ask":
            px = round_to_tick(fair + e if other is None else max(fair + e, other[0] - t), t, True)
        else:
            px = round_to_tick(fair - e if other is None else min(fair - e, other[0] + t), t, False)
        self._set_fair[(inst, side)] = fair
        return px


class StockMM(_CompMM):
    """stock_mm: quote the inside of the standalone stocks for the bots that cross the spread both ways.
    bid = min(best other bid + tick, ref - floor), ask = max(best other ask - tick, ref + floor), never through
    the other side; ref = stock fair - inv_skew * position / 95. Size = the full room on that side (the engine's
    quote sizing: position + every working order within the limit, hedged exposure / per_underlying, the taker's
    pair limits and band room); the 625 taker gets priority on room (_takes pulls our quote when it needs the
    room). Floor per stock by the FloorControl bandit over BANDIT_LEVELS["STOCK"]. A quote is kept until the
    reference moves >= 1 tick or someone is at or better than its price; volume changes are amends. At most
    max_req_per_s requests per rolling second. Log: stock_mm.csv, one row per fill with 1 s / 5 s markouts."""
    name = "stock_mm"
    requote_ticks = 1.0
    STOCKS = ("TSLA", "SAP", "UBER", "MU", "RDDT", "PLTR", "SNDK", "NVDA")

    def __init__(self, stocks=None, floor=0.03, size=95, inv_skew=0.04, max_req_per_s=5, strict=True):
        super().__init__(size, 0.0, 0.0)
        self.strict = strict          # False: the live25 requote rule and amends (live27)
        self.queue = False            # True: queue-holding requote rules (live29, see _queue_price)
        self.danger = defaultdict(int)            # inst -> quotes pulled by rule 1 (edge < 1 tick)
        self._danger_oids = set()
        self.extras = defaultdict(int)            # inst -> second orders added to restore size
        self.born = {}                            # oid -> time placed (queue age at fill)
        self.stocks_arg = stocks
        self.floor0, self.inv_skew, self.max_req_per_s = floor, inv_skew, max_req_per_s
        self.last_fair = {}
        self.blocked = lambda inst, side: False   # engine: prepos has a live order on (inst, side)
        self.quote_ids = set()                    # engine: our quote order ids (its _quotes values)
        self.filled = set()                       # (inst, side) filled since its last requote: may requote / grow
        self.fills = deque()          # (t, inst, q, price, fair, floor) waiting for the 5 s markout
        self.marks = {}               # fill index -> fair 1 s later
        self.csv = None

    def setup(self, defs):
        st = self.STOCKS if self.stocks_arg is None else (
            self.stocks_arg.split(",") if isinstance(self.stocks_arg, str) else self.stocks_arg)
        self.insts = [s for s in st if s in defs]
        self.inputs = list(self.insts)
        self.floor = {i: self.floor0 for i in self.insts}

    def open_log(self, log_dir):
        import csv
        import os
        path = os.path.join(log_dir, "stock_mm.csv")
        new = not os.path.exists(path)
        self.csv = csv.writer(open(path, "a", newline="", buffering=1))
        if new:
            self.csv.writerow(["time_ns", "stock", "q", "price", "fair", "floor", "edge", "markout_1s", "markout_5s",
                               "age_ms"])
        path = os.path.join(log_dir, "stock_mm_queue.csv")      # cumulative rule-1 pulls / second orders
        new = not os.path.exists(path)
        self.qcsv, self._q_next = csv.writer(open(path, "a", newline="", buffering=1)), 0
        if new:
            self.qcsv.writerow(["time_ns", "stock", "danger_pulls", "second_orders"])

    def opportunities(self, ctx):
        self._account(ctx)
        out = []
        for inst in self.insts:
            fair = ctx.fv(inst)
            if fair is None:
                continue
            self.last_fair[inst] = fair
            mine = {o.side: o for oid, o in ctx.orders.get(inst, {}).items() if oid in self.quote_ids}
            for side, sgn in (("bid", -1), ("ask", 1)):
                if self.blocked(inst, side):
                    continue                     # prepos rests there: no quote (an old one is withdrawn)
                px = self._price(ctx, inst, side, fair, mine.get(side), ctx.best(inst, side, exclude_own=True))
                if px is None:
                    continue
                out.append(Opp(self.name, inst, side, px, self.size, sgn * (px - fair), [], "quote",
                               band=ctx.in_group(inst) if hasattr(ctx, "in_group") else True))
        return out

    def _queue_price(self, inst, side, t, ref, fl, target, cur, other):
        """live29 queue-holding rules for a resting quote (edge vs the skewed fair `ref`):
        1. edge < 1 tick: pull (None; the engine always allows a withdrawal).
        2. 1 tick <= edge <= floor + 2 ticks: keep, whatever fair, skew, the floor or the others do.
        3. edge > floor + 2 ticks and someone else is better than us: move to the target (tightest price with
           edge >= floor, at most 1 tick better than the best other). 4. Never move because someone joined us."""
        if cur is None:
            return target
        sgn = 1 if side == "ask" else -1
        edge = sgn * (cur.price - ref)
        if edge < t - 1e-9:
            oid = getattr(cur, "order_id", None)
            if oid not in self._danger_oids:
                self._danger_oids.add(oid)
                self.danger[inst] += 1
            return None
        if edge <= fl + 2 * t + 1e-9:
            return cur.price
        behind = other is not None and sgn * (cur.price - other[0]) > 1e-9
        return target if behind else cur.price

    def _price(self, ctx, inst, side, fair, cur, other):
        t = ctx.tick(inst)
        ref = fair - self.inv_skew * ctx.pos.get(inst, 0) / 95.0
        fl = self.floor[inst]
        opp = ctx.best(inst, "ask" if side == "bid" else "bid", exclude_own=True)
        if side == "ask":
            target = round_to_tick(ref + fl, t, True)
            if other is not None:
                target = max(target, round_to_tick(other[0] - t, t, True))
            if opp is not None:
                target = max(target, round_to_tick(opp[0] + t, t, True))     # never cross
        else:
            target = round_to_tick(ref - fl, t, False)
            if other is not None:
                target = min(target, round_to_tick(other[0] + t, t, False))
            if opp is not None:
                target = min(target, round_to_tick(opp[0] - t, t, False))
        if self.queue:
            return self._queue_price(inst, side, t, ref, fl, target, cur, other)
        if cur is not None and abs(cur.price - target) > 1e-9 and not self.strict:
            # live25: keep until the reference moved >= 1 tick or someone is at or better than us
            ref0 = self._set_ref.get((inst, side))
            sgn = 1 if side == "ask" else -1
            improved_on = other is not None and sgn * (other[0] - cur.price) < 1e-9
            crossing = opp is not None and (cur.price <= opp[0] + 1e-9 if side == "ask" else cur.price >= opp[0] - 1e-9)
            through = (cur.price < ref + fl - 1e-9) if side == "ask" else (cur.price > ref - fl + 1e-9)
            if (ref0 is not None and abs(ref - ref0) < self.requote_ticks * t - 1e-9 and not improved_on
                    and not crossing and not through):
                return cur.price
        elif cur is not None and abs(cur.price - target) > 1e-9:
            # requote only if the target is >= 1 tick away AND (fair moved >= floor / 2 since the last quote OR
            # we are >= 1 tick worse than the best other), or after a fill, or when forced (crossing / inside floor)
            ref0 = self._set_ref.get((inst, side))
            sgn = 1 if side == "ask" else -1
            worse = other is not None and sgn * (cur.price - other[0]) >= t - 1e-9
            moved = ref0 is None or abs(ref - ref0) >= fl / 2 - 1e-9
            crossing = opp is not None and (cur.price <= opp[0] + 1e-9 if side == "ask" else cur.price >= opp[0] - 1e-9)
            through = (cur.price < ref + fl - 1e-9) if side == "ask" else (cur.price > ref - fl + 1e-9)
            far = abs(cur.price - target) >= t - 1e-9
            if not (crossing or through or (inst, side) in self.filled or (far and (moved or worse))):
                return cur.price
        if cur is None or abs(cur.price - target) > 1e-9:
            self._set_ref[(inst, side)] = ref
            self.filled.discard((inst, side))
        return target

    def record_fill(self, now, inst, q, price, oid=None):
        self.filled.add((inst, "bid" if q > 0 else "ask"))
        f = self.last_fair.get(inst)
        born = self.born.get(oid)
        if f is not None:
            self.fills.append([now, inst, q, price, f, self.floor.get(inst), None,
                               None if born is None else round((now - born) / 1e6, 1)])

    def slow(self, now, ctx):
        if getattr(self, "qcsv", None) is not None and now >= self._q_next:
            self._q_next = now + 10_000_000_000
            for inst in self.insts:
                self.qcsv.writerow([now, inst, self.danger[inst], self.extras[inst]])
        for r in self.fills:
            if r[6] is None and now >= r[0] + 1_000_000_000:
                r[6] = self.last_fair.get(r[1])
            elif r[6] is None:
                break
        while self.fills and now >= self.fills[0][0] + 5_000_000_000:
            t, inst, q, price, f, fl, f1, age = self.fills.popleft()
            f5 = self.last_fair.get(inst)
            if self.csv is not None:
                self.csv.writerow([t, inst, q, price, round(f, 4), fl, round((f - price) * q, 4),
                                   None if f1 is None else round((f1 - f) * q, 4),
                                   None if f5 is None else round((f5 - f) * q, 4), age])


class IdxMM(_CompMM):
    """Passive competitor-relative quotes (see _CompMM) in OB5X_ETF and the OB5X futures.
    Fair from the five stocks' bot pairs: X = sum(w_i S_i) / divisor, ETF = cash + mult * X, future = X e^{r tau}.
    Size = all the room left (position limit, band room). Hedged only inside the OB5X group (the engine's
    band: ETF vs index futures, by room); never in the stocks.
    Target: 500-lot IOCs in the ETF (~57/min) and 50-lot IOCs in each future (~52/min), zero markout."""
    name = "idx_mm"
    group_kind = "index"

    def __init__(self, etf_edge=0.05, fut_edge=0.15, size=1000, requote=0.03, skew=0.0, quote_futures=True):
        """quote_futures=False: quote the ETF only; the index futures stay hedge legs of the OB5X group
        (live 4 Dec: they took 41% of our actions for ~12 fills/min each)."""
        super().__init__(size, requote, skew)
        self.etf_edge, self.fut_edge, self.quote_futures = etf_edge, fut_edge, quote_futures

    def setup(self, defs):
        etf = [n for n in defs if _type(defs[n]) == "INDEX_TRACKING_ETF"]
        futs = sorted(n for n in defs if _type(defs[n]) == "INDEX_FUTURE")
        self.insts = etf + (futs if self.quote_futures else [])
        self.inputs = etf + futs + sorted(k for k in _index_weights(defs) if k in defs)
        self.floor = {i: self.etf_edge if i in etf else self.fut_edge for i in self.insts}


class Bot625Taker(Module):
    """Take stocks' quotes that sit >= X from the bots' fair (in practice the 625-lot bot's off-fair quotes).

    fair = mean of the non-625 bots' pair mids (FairValue.bots_fair: live inferred from aggregated books + trade
    ticks, BookBots); fs = fair - skew * d, d = the stock's position, or its group delta for a stock in a delta
    group (ASML, SAP: X, X_DUAL, futures). TSLA / NVDA are their own instrument groups on the exchange (the OB5X
    group is the ETF, index futures and options), so like the five standalone stocks they are capped at 95.
    Buy IOC at fs - X (rounded down) when the best ask <= fs - X; sell at fs + X likewise. Size = the book volume
    up to that price (size > 0: also <= size; 95 before 6 Dec); the engine caps it by the room to the far limit
    (short 95 -> up to 190) and ranks it by edge with the other takes (after hedges, before quotes). Group stocks
    only up to the room left to the band's upper bound, so a take never triggers a band hedge (no band: not traded).
    No hedge plan: the inventory is managed by the skew.
    comp3 validation of the aggregated detector: experiments/agg_detect.py.

    bandit: X per stock from LEVELS by a FloorBandit (epoch_s, half_life epochs); reward = sum over the epoch's
    fills of (fair at fill - price) * q + (fair markout_s later - fair at fill) * q.
    cooldown_ms: after an IOC in (stock, side), wait before the next one (live the book may not show our fill yet).
    Per IOC (log_dir: taker.csv; keep_log: .log): limit price, size, lots filled, avg price, fair, edge vs fair,
    quote age at the trigger (since the level's volume last rose), markout_s markout vs fair, got_zero (filled 0 =
    someone was faster).
    arm_after_s: log-only for the first arm_after_s seconds: detections are logged, nothing is sent; then it prints
    detections/min per stock and arms if there were any (else it stays off and checks again every arm_after_s).
    Every detection is logged (detections.csv; keep_log: .det_log) when it appears and whenever its outcome
    changes: sent, or the reason it was not: log_only, cooldown, group (band room), budget (request rate), limit
    (position room), self_trade, refused (guard)."""
    name = "bot625_taker"
    STOCKS = ("MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA")
    LEVELS = (0.03, 0.05, 0.08)
    LOG_TAKER, LOG_DETECTIONS = "taker.csv", "detections.csv"
    fast_sent = {}                   # bot order ids the network-thread fast path sent for (guard.FastPath.sent_oids)
    fill_rate = 0.9                  # EWMA share of IOCs that fill (replay/live: ~0.9 for the 625 taker)
    on_new = None                    # callback(stock, side, price) for each new bot order (bot625_preposition)
    min_x = {}                       # stock -> floor on X (prepos: the taker only takes residuals >= 0.10)

    def _bot_order(self, s, volume):
        """A new order of one of the bots this taker picks off (the 625-lot bot)."""
        return volume == 625

    def _fair_now(self, ctx, s):
        return ctx.fv_bots(s)

    def __init__(self, edge=0.05, size=0, skew=0.0005, stocks=None, bandit=True, epoch_s=10.0, half_life=6.0,
                 markout_s=2.0, cooldown_ms=25.0, keep_log=False, arm_after_s=60.0, levels=None,
                 price_at_level=False):
        self.edge, self.size, self.skew = edge, int(size), skew
        if levels is not None:
            self.LEVELS = tuple(sorted(levels))
        # price_at_level: the IOC's limit is the detected off-fair level's price (fills only there or better),
        # not fs -/+ X; X stays the detection threshold
        self.price_at_level = price_at_level
        self.arm_ns = int(arm_after_s * 1e9)
        self.armed = self.arm_ns <= 0
        self.arm_at = None                  # ns of the next arming check
        self.det = {}                       # (stock, side) -> (price, outcome) last logged
        self.det_n = defaultdict(int)       # stock -> detections in the current log-only window
        self.det_log = [] if keep_log else None
        self.det_csv = None
        self.min_edge = 0.0                 # the engine's required edge: X is applied here
        self.stocks_arg = stocks
        self.use_bandit, self.epoch_ns, self.hl = bandit, int(epoch_s * 1e9), half_life
        self.markout_ns, self.cooldown_ns = int(markout_s * 1e9), int(cooldown_ms * 1e6)
        self.log = [] if keep_log else None
        self.csv = None
        # order_feed (engine taker_order_feed): 625-lot orders from the per-order feed, by order id
        self.order_feed = False
        self.track = {}           # 625 order id -> dict(stock, side (the 625 order's), price, rem, exch, seen, sent)
        self.recent_new = {}      # (stock, 625 side, price) -> (order event exch ns, wall ns we saw it), last 2 s
        self.book_first = {}      # (stock, 625 side, price) -> wall ns the book detector first saw it, last 2 s

    def setup(self, defs):
        st = self.STOCKS if self.stocks_arg is None else (
            self.stocks_arg.split(",") if isinstance(self.stocks_arg, str) else self.stocks_arg)
        self.stocks = [s for s in st if s in defs]
        self.inputs = list(self.stocks)
        start = min(range(len(self.LEVELS)), key=lambda i: abs(self.LEVELS[i] - self.edge))
        self.bandits = {s: FloorBandit(self.LEVELS, start, self.hl, seed=k) for k, s in enumerate(self.stocks)} \
            if self.use_bandit else {}
        self.x = {s: self.LEVELS[start] if self.use_bandit else self.edge for s in self.stocks}
        self.arm = {s: start for s in self.stocks}
        self.epoch = {s: (None, 0) for s in self.stocks}     # stock -> (epoch end ns, epoch number)
        self.epoch_recs = defaultdict(list)                   # (stock, epoch number) -> records
        self.last_sent = {}                                    # (stock, side) -> ns
        self.open = {}                                         # order id -> record
        self.pending = deque()                                 # records waiting for their markout
        self.closing = deque()                                 # (stock, epoch number, arm, scoring ns)
        self._next_slow = 0

    def open_log(self, log_dir):
        import csv
        import os
        path = os.path.join(log_dir, self.LOG_TAKER)
        new = not os.path.exists(path)
        self.csv = csv.writer(open(path, "a", newline="", buffering=1))
        if new:
            self.csv.writerow(["time_ns", "stock", "side", "X", "limit", "size", "filled", "avg_px", "fair",
                               "edge", "quote_age_ms", "markout", "got_zero"])
        path = os.path.join(log_dir, self.LOG_DETECTIONS)
        new = not os.path.exists(path)
        self.det_csv = csv.writer(open(path, "a", newline="", buffering=1))
        if new:
            self.det_csv.writerow(["time_ns", "stock", "side", "price", "volume", "fair", "edge", "X", "src",
                                   "quote_age_ms", "outcome"])

    def _detect(self, now, s, side, px, vol, fair, x, src, age, outcome):
        """Log a detection when it is new (stock, side, price) or its outcome changed."""
        key = (s, side)
        last = self.det.get(key)
        if last is not None and last == (px, outcome):
            return
        if last is None or last[0] != px:
            self.det_n[s] += 1
        self.det[key] = (px, outcome)
        edge = (fair - px) if side == "bid" else (px - fair)
        row = [now, s, side, px, vol, round(fair, 4), round(edge, 4), x, src,
               None if age is None else round(age, 1), outcome]
        if self.det_csv is not None:
            self.det_csv.writerow(row)
        if self.det_log is not None:
            self.det_log.append(row)

    def on_skip(self, o, reason, now):
        m = getattr(o, "meta", {})
        self._detect(now, o.instrument, o.side, m.get("best"), m.get("vol"), m.get("fair"), m.get("x"),
                     m.get("src"), m.get("age"), reason)

    def _check_arm(self, now):
        if self.arm_at is None:
            self.arm_at = now + self.arm_ns
            return
        if now < self.arm_at:
            return
        mins = self.arm_ns / 6e10
        per = " ".join(f"{s}={self.det_n[s] / mins:.1f}" for s in self.stocks)
        self.armed = sum(self.det_n.values()) > 0
        print(f"[bot625_taker] log-only {self.arm_ns / 1e9:.0f} s: detections/min {per} -> "
              f"{'ARMED' if self.armed else 'NOT armed (no detections), checking again'}", file=sys.stderr, flush=True)
        self.det_n.clear()
        self.arm_at = now + self.arm_ns

    def _roll_epoch(self, s, now):
        end, k = self.epoch[s]
        if end is not None and now < end:
            return
        if end is not None:
            self.closing.append((s, k, self.arm[s], end + self.markout_ns + 500_000_000))
        if self.bandits:
            self.arm[s] = self.bandits[s].choose()
            self.x[s] = self.LEVELS[self.arm[s]]
        self.epoch[s] = (now + self.epoch_ns, k + 1)

    def _on_order_events(self, s, events, wall):
        for o in events:
            if o.order_type != "limit":
                continue
            if o.action == "new":
                if self._bot_order(s, o.volume):
                    stamp = getattr(o, "timestamp", None)
                    exch = (stamp - _EPOCH) // _US * 1000 if stamp is not None else None
                    self.track[o.order_id] = dict(stock=s, side=o.side, price=o.price, rem=o.volume, exch=exch,
                                                  seen=wall, sent=False)
                    if self.on_new is not None:        # bot625_preposition
                        self.on_new(s, o.side, o.price)
                    self.recent_new[(s, o.side, round(o.price, 6))] = (exch, wall)
                continue
            t = self.track.get(o.order_id)
            if t is None:
                continue
            if o.action in ("fill", "cancelled") or o.volume <= 0:
                del self.track[o.order_id]
            else:
                t["rem"] = o.volume

    def _prune(self, wall):
        for d in (self.recent_new, self.book_first):
            if len(d) > 200:
                for k in [k for k, v in d.items() if wall - (v[1] if isinstance(v, tuple) else v) > 2_000_000_000]:
                    del d[k]
        if len(self.track) > 200:     # missed cancels (a reconnect): the 625 bot's orders live ~1.3 s
            for k in [k for k, t in self.track.items() if wall - t["seen"] > 10_000_000_000]:
                del self.track[k]

    def _order_opportunities(self, ctx, fair_of, room=None):
        """One IOC per 625 order id: at its price, for its remaining volume (the engine caps it by room)."""
        out = []
        for oid, t in self.track.items():
            if t["sent"] or t["rem"] < 1 or oid in self.fast_sent:   # fast_sent: the fast path took it
                continue
            s, p = t["stock"], t["price"]
            fs = fair_of.get(s)
            if fs is None:
                continue
            f, fs = fs
            x, tick = max(self.x[s], self.min_x.get(s, 0.0)), ctx.tick(s)
            if t["side"] == "ask":          # resting 625 ask below fair: buy it
                side, ok = "bid", p <= round_to_tick(fs - x, tick, False) + 1e-9
            else:
                side, ok = "ask", p >= round_to_tick(fs + x, tick, True) - 1e-9
            if not ok:
                continue
            meta = dict(fair=f, x=x, best=p, vol=t["rem"], src="order", age=None, oid=oid, trigger="order")
            size = min(t["rem"], (room or ctx.taker_room)(s, side))
            if not self.armed or size < 1:
                self._detect(ctx.now, s, side, p, t["rem"], f, x, "order", None,
                             "log_only" if not self.armed else "group")
                continue
            o = Opp(self.name, s, side, p, int(size), (f - p) if side == "bid" else (p - f), [], "take")
            o.meta = meta
            out.append(o)
        return out

    def opportunities(self, ctx):
        out = []
        if not self.armed:
            self._check_arm(ctx.now)
        order_keys = set()
        if self.order_feed and getattr(ctx, "order_events", None) is not None:
            wall = time.time_ns()
            for s in self.stocks:
                self._on_order_events(s, ctx.order_events(s), wall)
            self._prune(wall)
            fair_of = {}
            for s in self.stocks:
                f = ctx.fv_bots(s)
                if f is not None:
                    d = ctx.gdelta(s) if ctx.in_group(s) else ctx.pos.get(s, 0)
                    fair_of[s] = (f, f - self.skew * d)
            out = self._order_opportunities(ctx, fair_of)
            order_keys = {(o.instrument, o.side, round(o.price, 6)) for o in out}
        for s in self.stocks:
            self._roll_epoch(s, ctx.now)
            f = ctx.fv_bots(s)
            if f is None:
                self.det.pop((s, "bid"), None)
                self.det.pop((s, "ask"), None)
                continue
            in_group = ctx.in_group(s)
            d = ctx.gdelta(s) if in_group else ctx.pos.get(s, 0)
            fs = f - self.skew * d
            x, t = max(self.x[s], self.min_x.get(s, 0.0)), ctx.tick(s)
            book = ctx.books.get(s)
            if book is None:
                continue
            for side, lv, lim, ok in (("bid", book.asks, round_to_tick(fs - x, t, False), lambda p, l: p <= l + 1e-9),
                                      ("ask", book.bids, round_to_tick(fs + x, t, True), lambda p, l: p >= l - 1e-9)):
                if not lv or not ok(lv[0].price, lim):
                    self.det.pop((s, side), None)
                    continue
                opp_side = "ask" if side == "bid" else "bid"
                if self.price_at_level:
                    lim, vol = lv[0].price, lv[0].volume
                else:
                    vol = sum(q.volume for q in lv if ok(q.price, lim))
                meta = dict(fair=f, x=x, best=lv[0].price, vol=vol, src=ctx.quote_src(s, opp_side, lv[0].price),
                            age=ctx.quote_age(s, opp_side, lv[0].price), trigger="book")
                why = None
                if self.order_feed:
                    key = (s, opp_side, round(lv[0].price, 6))
                    if key not in self.book_first:
                        self.book_first[key] = time.time_ns()
                    if (s, side, key[2]) in order_keys:
                        continue           # the order path takes it in this pass
                    if any(t["sent"] and t["stock"] == s and t["side"] == opp_side and abs(t["price"] - lv[0].price)
                           < 1e-9 for t in self.track.values()):
                        why = "dup"        # this 625 order id was already taken
                if not self.armed:
                    why = "log_only"
                elif ctx.now - self.last_sent.get((s, side), -10**18) < self.cooldown_ns:
                    why = "cooldown"
                size = min(vol, self.size if self.size > 0 else vol, ctx.taker_room(s, side))
                if why is None and size < 1:
                    why = "group"
                if why is not None:
                    self._detect(ctx.now, s, side, lv[0].price, vol, f, x, meta["src"], meta["age"], why)
                    continue
                edge = (f - lv[0].price) if side == "bid" else (lv[0].price - f)
                o = Opp(self.name, s, side, lim, int(size), edge, [], "take")
                o.meta = meta
                out.append(o)
        return out

    def on_sent(self, oid, o, size, now):
        self.last_sent[(o.instrument, o.side)] = now
        m = getattr(o, "meta", {})
        if self.order_feed:              # one IOC per 625 order id, whichever path sent it
            side625 = "ask" if o.side == "bid" else "bid"
            for t in self.track.values():
                if t["stock"] == o.instrument and t["side"] == side625 and abs(t["price"] - o.price) < 1e-9:
                    t["sent"] = True
        self._detect(now, o.instrument, o.side, m.get("best"), m.get("vol"), m.get("fair"), m.get("x"),
                     m.get("src"), m.get("age"), f"sent {size}")
        rec = dict(t=now, stock=o.instrument, side=o.side, x=m.get("x"), limit=o.price, size=size, filled=0,
                   notional=0.0, fair=m.get("fair"), age=m.get("age"), epoch=self.epoch[o.instrument][1])
        self.open[oid] = rec
        self.pending.append(rec)
        self.epoch_recs[(o.instrument, rec["epoch"])].append(rec)

    def on_fill(self, oid, q, price, now):
        rec = self.open.get(oid)
        if rec is not None:
            rec["filled"] += abs(q)
            rec["notional"] += abs(q) * price

    def slow(self, now, ctx):
        if now < self._next_slow:
            return
        self._next_slow = now + 100_000_000
        while self.pending and now >= self.pending[0]["t"] + self.markout_ns:
            r = self.pending.popleft()
            f2 = self._fair_now(ctx, r["stock"])
            sg = 1 if r["side"] == "bid" else -1
            q = r["filled"]
            self.fill_rate += 0.05 * ((q > 0) - self.fill_rate)
            avg = r["notional"] / q if q else None
            r["edge"] = sg * (r["fair"] - avg) * q if q else 0.0
            r["markout"] = sg * (f2 - r["fair"]) * q if q and f2 is not None else 0.0
            row = [r["t"], r["stock"], r["side"], r["x"], r["limit"], r["size"], q,
                   None if avg is None else round(avg, 4), round(r["fair"], 4), round(r["edge"], 4),
                   None if r["age"] is None else round(r["age"], 1), round(r["markout"], 4), int(q == 0)]
            if self.csv is not None:
                self.csv.writerow(row)
            if self.log is not None:
                self.log.append(row)
        for oid in [k for k, v in self.open.items() if now - v["t"] > self.markout_ns + 1_000_000_000]:
            del self.open[oid]
        while self.closing and now >= self.closing[0][3]:
            s, k, arm, _ = self.closing.popleft()
            recs = self.epoch_recs.pop((s, k), [])
            if self.bandits:
                self.bandits[s].update(arm, sum(r.get("edge", 0.0) + r.get("markout", 0.0) for r in recs))


class _QuoteIds:
    """Live view of the engine's quote order ids (membership only)."""

    def __init__(self, engine):
        self.e = engine

    def __contains__(self, oid):
        return oid in self.e._quotes.values()


class Preposition:
    """bot625_preposition (engine prepos=true): rest one limit order per stock where the 625 bot's next sweep will
    land. Each 1.3 s cycle the 625 bot sends a bid and, ~60 ms later, an ask; exactly one of them is >= 0.05
    through the non-625 fair in ~90% of cycles, and that side alternates cycle to cycle (~92%, comp4; sweep2.py:
    its sweep fills ~520-625 lots, mostly other traders' resting 190s at 0.07-0.09 from fair). After a through-
    fair 625 order on side S, the next one is on the other side and sells into bids (S = bid) / buys from asks:
    so we rest on S at fair -/+ x, sized to the room to the far limit (the engine's capacity: position + every
    working order, the taker's trial / pair / per_underlying room, the hedged exposure). Kept until filled, until
    the prediction flips (then deleted and replaced on the other side), or replaced when fair moves > cancel
    against it. Sends rank after the taker's IOCs and before quote updates. Book fallback (no order feed): a
    level >= trigger through fair is taken as a 625 order. Log: prepos.csv, one row per order when it ends."""
    name = "bot625_preposition"
    STOCKS = ("MU", "PLTR", "RDDT", "SNDK", "UBER", "NVDA")

    def __init__(self, x=0.07, stocks=None, cancel=0.03, trigger=0.05, min_size=10, max_wait_ms=1000.0,
                 markout_s=2.0):
        self.x, self.cancel, self.trigger, self.min_size = float(x), float(cancel), float(trigger), int(min_size)
        self.stocks = tuple(stocks.split(",")) if isinstance(stocks, str) else tuple(stocks or self.STOCKS)
        self.max_wait_ns, self.markout_ns = int(max_wait_ms * 1e6), int(markout_s * 1e9)
        self.pred = {}            # stock -> (our side, event ns, placed for it)
        self.cur = {}             # stock -> record of our working order
        self.book_seen = {}       # stock -> (side, price, ns) of the last book-fallback event
        self.pending = deque()    # ended records waiting for their markout
        self.csv = None

    def setup(self, defs):
        self.stocks = tuple(s for s in self.stocks if s in defs)

    def open_log(self, log_dir):
        import csv
        import os
        path = os.path.join(log_dir, "prepos.csv")
        new = not os.path.exists(path)
        self.csv = csv.writer(open(path, "a", newline="", buffering=1))
        if new:
            self.csv.writerow(["time_ns", "stock", "side", "X", "price", "size", "fair", "event_ms", "filled",
                               "avg_px", "edge", "markout", "end", "life_ms"])

    def on_625(self, s, side, price, fair, now):
        """A new 625 order (order feed or book fallback): through fair by >= trigger -> predict the next side."""
        if s not in self.stocks or fair is None:
            return
        through = (price - fair) if side == "bid" else (fair - price)
        if through >= self.trigger - 1e-9:
            self.pred[s] = (side, now, False)

    def book_events(self, ctx):
        for s in self.stocks:
            f, book = ctx.fv_bots(s), ctx.books.get(s)
            if f is None or book is None:
                continue
            for side, lv in (("bid", book.bids), ("ask", book.asks)):
                if lv and ((lv[0].price - f) if side == "bid" else (f - lv[0].price)) >= self.trigger - 1e-9:
                    last = self.book_seen.get(s)
                    if last is None or last[:2] != (side, lv[0].price) or ctx.now - last[2] > 500_000_000:
                        self.book_seen[s] = (side, lv[0].price, ctx.now)
                        self.on_625(s, side, lv[0].price, f, ctx.now)

    def on_fill(self, oid, q, price, now):
        for r in self.cur.values():
            if r["oid"] == oid:
                r["filled"] += abs(q)
                r["notional"] += abs(q) * price

    def end(self, s, why, now):
        r = self.cur.pop(s)
        r["end"], r["end_ns"] = why, now
        self.pending.append(r)

    def slow(self, now, ctx):
        while self.pending and now >= self.pending[0]["end_ns"] + self.markout_ns:
            r = self.pending.popleft()
            q, f2 = r["filled"], ctx.fv_bots(r["stock"])
            sg = 1 if r["side"] == "bid" else -1
            avg = r["notional"] / q if q else None
            edge = sg * (r["fair"] - avg) * q if q else 0.0
            mark = sg * (f2 - r["fair"]) * q if q and f2 is not None else 0.0
            if self.csv is not None:
                self.csv.writerow([r["t"], r["stock"], r["side"], self.x, r["price"], r["size"], round(r["fair"], 4),
                                   round((r["t"] - r["event"]) / 1e6, 1), q, None if avg is None else round(avg, 4),
                                   round(edge, 4), round(mark, 4), r["end"], round((r["end_ns"] - r["t"]) / 1e6, 1)])


class FutBotTaker(Bot625Taker):
    """Pick off the futures maker bots from the per-order feed (comp4: experiments/instruments_comp4/).

    Each ASML future has 100- and 150-lot maker bots; ~1,270 orders/h per future arrive >= 0.10 on our side of
    fair (fair = the non-625 ASML fair x e^(r tau), FairValue), avg edge 0.29; ~85 lots are swept on arrival and
    the ~40-50 left are taken by others within 9-35 ms. A "new" limit order of a bot size at >= X from fair
    (X per instrument from LEVELS by the bandit) -> IOC at its price for its remaining volume, once per order id.
    No book fallback. No hedge plan: the delta goes into the ASML group (band hedge outside the band; with the
    engine's group_risk, the 85-unit admission cap). duals / etf: also ASML_DUAL and SAP_DUAL (100/150-lot bots)
    / OB5X_ETF (500/750-lot bots), off by default. Logs: fut_taker.csv, fut_detections.csv."""
    name = "fut_bot_taker"
    LEVELS = (0.10, 0.15, 0.20)
    LOG_TAKER, LOG_DETECTIONS = "fut_taker.csv", "fut_detections.csv"
    fill_rate = 0.6

    def __init__(self, duals=False, etf=False, edge=0.10, skew=0.0, **kw):
        super().__init__(edge=edge, skew=skew, arm_after_s=0.0, price_at_level=True, **kw)
        self.duals, self.etf = duals, etf
        self.order_feed = True
        self.sizes = {}

    def setup(self, defs):
        insts = sorted(n for n, d in defs.items() if _type(d) == "STOCK_FUTURE" and d.base_instrument_id == "ASML")
        if self.duals:
            insts += [n for n in ("ASML_DUAL", "SAP_DUAL") if n in defs]
        self.sizes = {n: (100, 150) for n in insts}
        if self.etf:
            for n, d in defs.items():
                if _type(d) == "INDEX_TRACKING_ETF":
                    insts.append(n)
                    self.sizes[n] = (500, 750)
        self.stocks_arg = insts
        super().setup(defs)
        self.inputs = list(self.stocks) + [b for b in ("ASML", "SAP") if b in defs]

    def _bot_order(self, s, volume):
        return volume in self.sizes.get(s, ())

    def _fair_now(self, ctx, s):
        return ctx.fv_stock(s)

    def opportunities(self, ctx):
        events = getattr(ctx, "order_events", None)
        if events is None:
            return []
        wall = time.time_ns()
        fair_of = {}
        for s in self.stocks:
            self._roll_epoch(s, ctx.now)
            self._on_order_events(s, events(s), wall)
            f = ctx.fv_stock(s)
            if f is not None:
                fair_of[s] = (f, f - self.skew * ctx.gdelta(s) * ctx.w(s))
        self._prune(wall)
        # sized by the engine: position limit, the group admission cap (group_risk), not the band
        return self._order_opportunities(ctx, fair_of, room=lambda s, side: 10**9)


class _OptionStrategy(Module):
    """Valuation, freshness checks and delta tracking shared by option strategies."""

    def __init__(self, min_edge, size, max_age_ms, rebalance_band):
        if not (math.isfinite(min_edge) and min_edge > 0 and isinstance(size, int) and size > 0
                and math.isfinite(max_age_ms) and max_age_ms > 0
                and math.isfinite(rebalance_band) and rebalance_band >= 0.5):
            raise ValueError(f"invalid {self.name} parameters")
        self.min_edge, self.size = min_edge, size
        self.max_age_ns = int(max_age_ms * 1e6)
        self.rebalance_band = rebalance_band
        self._positions = defaultdict(int)
        self._deltas = {}
        self._hedge_targets = {}

    def setup(self, defs):
        self.valuation = _option_observer(defs, getattr(self, "volatility", 3.0))
        self.inputs = self.valuation.inputs

    def _fresh(self, ctx, ref):
        if hasattr(ctx.ex, "sim_public_book_ns"):
            ns = ctx.ex.sim_public_book_ns(ref)
        else:
            stamp = getattr(ctx.books[ref], "timestamp", None)
            if stamp is None:
                return False
            stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
            ns = round(stamp.timestamp() * 1e9)
        return ns is not None and 0 <= ctx.now - ns <= self.max_age_ns

    def record_fill(self, instrument, lots, plans):
        self._positions[instrument] += lots
        if not self._positions[instrument]:
            del self._positions[instrument]
            self._deltas.pop(instrument, None)
        elif plans:
            self._deltas.setdefault(instrument, plans[0][0])

    def hedge_exposure(self, ctx):
        """Delta by hedge instrument using live marks or the last mark when the book is unavailable."""
        exposure = defaultdict(float)
        if not self._positions:
            return exposure
        rows = self.valuation.snapshot(ctx)
        for instrument, lots in self._positions.items():
            row = rows[instrument]
            ref, delta = row["reference"], row["hedge_delta"]
            if delta is not None and row["tau"] > 0 and self._fresh(ctx, ref):
                self._deltas[instrument] = (ref, delta)
            # Freeze the last usable delta if the reference disappears. The fill's
            # quote delta provides a fallback for inventory we have just opened.
            if instrument in self._deltas:
                ref, delta = self._deltas[instrument]
                exposure[ref] += lots * delta
        return exposure

    def hedge_adjustments(self, ctx):
        """Adjust whole-lot targets for this module's filled inventory, net by hedge instrument."""
        yield from _delta_changes(self.hedge_exposure(ctx), self._hedge_targets, self.rebalance_band)


def _delta_changes(exposure, targets, band):
    for ref in sorted(exposure.keys() | targets.keys()):
        delta = exposure.get(ref, 0.0)
        previous = targets.get(ref, 0)
        if delta and abs(delta + previous) < band:
            continue
        target = round(-delta)
        if target != previous:
            if target:
                targets[ref] = target
            else:
                targets.pop(ref, None)
            yield ref, target - previous


class _OptionGroupRisk:
    """Worst-case group delta and gross option inventory if working orders fill independently."""

    def __init__(self, weights, positions, orders, owed, cap):
        self.weights = weights
        self.positions = positions
        self.cap = cap
        self.working = defaultdict(int, orders)
        self.bounds = defaultdict(lambda: [0.0, 0.0])
        self.unknown = set()
        self.gross = defaultdict(int)
        for inst, (group, weight, option) in weights.items():
            pos = positions.get(inst, 0)
            bid, ask = self.working[inst, "bid"], self.working[inst, "ask"]
            if option:
                self.gross[group] += max(abs(pos + bid), abs(pos - ask))
            if weight is None:
                if pos or bid or ask:
                    self.unknown.add(group)
                continue
            low, high = self.bounds[group]
            debt = owed.get(inst, 0.0) if not option else 0.0
            self.bounds[group] = [low + pos * weight + min(0, bid * weight) + min(0, -ask * weight)
                                 + min(0, debt * weight),
                                  high + pos * weight + max(0, bid * weight) + max(0, -ask * weight)
                                  + max(0, debt * weight)]

    def room(self, inst, side, size, existing=0):
        group, weight, option = self.weights[inst]
        if weight is None or group in self.unknown:
            return 0
        sign = 1 if side == "bid" else -1
        direction = sign * weight
        if direction:
            low, high = self.bounds[group]
            used = (high if direction > 0 else -low) - existing * abs(weight)
            # Leave five delta units for fair movement and asynchronous position updates.
            size = min(size, math.floor((85 - used + 1e-9) / abs(weight)))
        if option:
            pos = self.positions.get(inst, 0)
            bid, ask = self.working[inst, "bid"], self.working[inst, "ask"]
            worst = max(abs(pos + bid), abs(pos - ask))
            room = self.cap - (self.gross[group] - worst)
            size = min(size, room - sign * pos - self.working[inst, side] + existing)
        return max(0, size)

    def reserve(self, inst, side, lots):
        group, weight, option = self.weights[inst]
        sign = 1 if side == "bid" else -1
        if option:
            p = self.positions.get(inst, 0)
            before = max(abs(p + self.working[inst, "bid"]), abs(p - self.working[inst, "ask"]))
        self.working[inst, side] += lots
        if option:
            after = max(abs(p + self.working[inst, "bid"]), abs(p - self.working[inst, "ask"]))
            self.gross[group] += after - before
        if weight:
            self.bounds[group][int(sign * weight > 0)] += sign * weight * lots


class OptionMM(_OptionStrategy):
    """Two-sided option quotes managed by the common allocator."""
    name = "option_mm"

    def __init__(self, min_edge=0.15, size=3, skew=0.005, max_age_ms=1000, dynamic=True,
                 rebalance_band=0.5, underlying=None, sweep_window_ms=None, max_quote_sides=None):
        super().__init__(min_edge, size, max_age_ms, rebalance_band)
        if not (math.isfinite(skew) and skew >= 0):
            raise ValueError("invalid option_mm skew")
        self.skew, self.dynamic = skew, dynamic
        self.underlying = underlying
        if max_quote_sides is not None and (type(max_quote_sides) is not int or max_quote_sides < 1):
            raise ValueError("max_quote_sides must be a positive integer")
        self.max_quote_sides = max_quote_sides
        self.sweep_window = None
        if sweep_window_ms is not None:
            start, end = sweep_window_ms
            if underlying != "ASML" or not all(math.isfinite(x) for x in (start, end)) or not 0 <= start < end:
                raise ValueError("sweep timing requires ASML and an increasing nonnegative window in ms")
            self.sweep_window = round(start * 1e6), round(end * 1e6)
            if self.sweep_window[0] >= self.sweep_window[1]:
                raise ValueError("sweep window is below clock resolution")
        self.final = False
        self.sweep_signals = 0
        self.sweep_quote_passes = 0
        self.reset_sweeps()

    def setup(self, defs):
        if self.underlying is not None:
            defs = {iid: d for iid, d in defs.items()
                    if _type(d) not in ("STOCK_OPTION", "INDEX_OPTION")
                    or (d.base_instrument_id or d.index_id) == self.underlying}
        super().setup(defs)
        if self.sweep_window is not None:
            chains = defaultdict(list)
            for iid in self.valuation.sources:
                d = defs[iid]
                kind = getattr(d.option_kind, "name", d.option_kind)
                if d.strike is not None and kind in ("CALL", "PUT"):
                    chains[d.expiry].append((d.strike, kind, iid))
            self.sweep_next = {}
            for chain in chains.values():
                names = [iid for _, _, iid in sorted(chain)]
                self.sweep_next.update(zip(names, names[1:]))

    FINAL_FLOORS = (0.10, 0.15, 0.20)

    def configure_final(self, scores, floor, cap, minimum):
        import json
        with open(scores, encoding="utf-8-sig") as file:
            priors = json.load(file)
        if not isinstance(priors, dict) or not priors:
            raise ValueError("option_scores must map instrument identifiers to three quote scores")
        if any(not isinstance(arms, list) or len(arms) != 3 or not all(
                type(score) in (float, int) and math.isfinite(score) for score in arms)
               for arms in priors.values()):
            raise ValueError("option_scores requires three finite scores per instrument")
        if floor is not None and floor not in self.FINAL_FLOORS:
            raise ValueError("option_floor must be 0.10, 0.15 or 0.20")
        if type(cap) is not int or cap < 1 or not math.isfinite(minimum) or minimum < 0:
            raise ValueError("invalid option_cap or option_min_score")
        if self.underlying or self.sweep_window is not None:
            raise ValueError("final option quoting selects contracts from the score file")
        self.final = True
        self.size = 50
        self.cap, self.minimum_score = cap, minimum
        self.fixed_arm = self.FINAL_FLOORS.index(floor) if floor is not None else None
        self.scores = {iid: list(arms) for iid, arms in priors.items()}
        self.arms = {}
        self.bandits = {}
        for iid, scores in self.scores.items():
            start = max(range(3), key=scores.__getitem__) if self.fixed_arm is None else self.fixed_arm
            self.arms[iid] = start
            bandit = FloorBandit(self.FINAL_FLOORS, start=start, half_life=6, seed=sum(map(ord, iid)))
            for arm, prior in enumerate(scores):
                bandit.n[arm], bandit.s[arm], bandit.ss[arm] = 4, 4 * prior, 4 * prior**2
            self.bandits[iid] = bandit
        self._quote_anchor = {}
        self._quote_fills = {}
        self._arm_requests = defaultdict(int)
        self._arm_edge = defaultdict(float)
        self._next_epoch = None
        self.cap_checks = 0
        self.cap_bound = 0
        self.risk_bound = 0
        self.futures_offset = {}
        self.future_bots = None
        self.future_books = {}

    def reference(self, ctx, iid, fair):
        if _type(ctx.defs[iid]) == "STOCK":
            return fair.bots_fair(iid)
        if fair.maker_mid(iid) is not None:
            return fair(iid, ctx, quote=True)
        # The price-only live feed has no recognized maker order IDs for futures.
        # Estimate the same slow offset with their two-sided external book.
        if self.future_bots is None:
            self.future_bots = BookBots({name: (100, 150) for name, d in ctx.defs.items()
                                         if _type(d) == "INDEX_FUTURE"})
        book = ctx.books.get(iid)
        if book is not self.future_books.get(iid):
            self.future_books[iid] = book
            self.future_bots.update(iid, book, (), ctx.now)
        mid, base = self.future_bots.fair(iid), fair(iid, ctx)
        if mid is None or base is None or fair.offset_hl is None:
            return mid
        previous, stamp = self.futures_offset.get(iid, (mid - base, ctx.now))
        alpha = (1 - 0.5 ** ((ctx.now - stamp) / 1e9 / fair.offset_hl)
                 if fair.offset_hl > 0 else 1.0)
        offset = previous + alpha * (mid - base - previous)
        self.futures_offset[iid] = offset, ctx.now
        return base + offset

    def request_score(self, iid):
        return self.scores[iid][self.arms[iid]] if iid in self.scores else 0.0

    def count_requests(self, iid, count):
        if iid in self.arms and count:
            self._arm_requests[iid, self.arms[iid]] += count

    def quote_live(self, oid, opportunity):
        key = opportunity.instrument, opportunity.side
        self._quote_anchor[key] = (oid, opportunity.option_fair)
        self._quote_fills[oid] = (opportunity.instrument, self.arms[opportunity.instrument],
                                  opportunity.option_fair)

    def count_fill(self, oid, quantity, price, mark):
        if oid in self._quote_fills:
            iid, arm, placed_fair = self._quote_fills[oid]
            self._arm_edge[iid, arm] += ((placed_fair if mark is None else mark) - price) * quantity

    def _roll_final_epoch(self, now):
        if self._next_epoch is None:
            self._next_epoch = now + 30_000_000_000
        if now < self._next_epoch:
            return
        self._next_epoch = now + 30_000_000_000
        for (iid, arm), requests in self._arm_requests.items():
            reward = self._arm_edge.pop((iid, arm), 0.0) / requests
            old = self.scores[iid][arm]
            self.scores[iid][arm] = old + (1 - 0.5 ** (requests / 20)) * (reward - old)
            self.bandits[iid].update(arm, reward)
        self._arm_requests.clear()
        if self.fixed_arm is None:
            for iid, policy in self.bandits.items():
                viable = [i for i, score in enumerate(self.scores[iid]) if score > self.minimum_score]
                if viable:
                    arm = policy.choose()
                    self.arms[iid] = arm if arm in viable else max(viable, key=self.scores[iid].__getitem__)

    def _final_opportunities(self, ctx):
        self._roll_final_epoch(ctx.now)
        out = []
        for iid, row in self.valuation.snapshot(ctx).items():
            score = self.request_score(iid)
            ref, fair = row["reference"], row["fair"]
            if score <= self.minimum_score or fair is None or row["tau"] <= 0 or ctx.defs[iid].paused:
                continue
            if not self._fresh(ctx, ref):
                continue
            floor, tick = self.FINAL_FLOORS[self.arms[iid]], ctx.tick(iid)
            pos = ctx.pos.get(iid, 0)
            bounds = getattr(ctx.defs[iid], "price_limit", None)
            for side, sign, opposite in (("bid", 1, "ask"), ("ask", -1, "bid")):
                competitor = ctx.best(iid, side, True)
                contra = ctx.best(iid, opposite)
                limit = sign * fair - floor
                if competitor:
                    limit = min(limit, sign * competitor[0] + tick)
                if contra:
                    limit = min(limit, sign * contra[0] - tick)
                price = round_to_tick(sign * limit, tick, sign < 0)
                anchor = self._quote_anchor.get((iid, side))
                old = ctx.orders.get(iid, {}).get(anchor[0]) if anchor else None
                if (old and sign * (fair - old.price) >= floor - 1e-9
                        and (not contra or sign * (contra[0] - old.price) > 1e-9)
                        and (bounds is None or bounds.min <= old.price <= bounds.max)
                        and abs(anchor[1] - fair) < tick / 2 - 1e-9
                        and (not competitor or sign * (competitor[0] - old.price) <= 1e-9)):
                    price = old.price
                if price <= 0 or bounds is not None and not bounds.min <= price <= bounds.max:
                    continue
                size = min(-sign * pos, self.size) if sign * pos < 0 else self.size
                o = Opp(self.name, iid, side, price, size, sign * (fair - price), kind="quote")
                o.option_score, o.option_fair = score, fair
                out.append(o)
        return out

    def reset_sweeps(self):
        self._sweep_times = {}

    def _poll_sweeps(self, exchange, now):
        feed = getattr(exchange, "_i", None)
        if feed is None or not hasattr(feed, "poll_new_orders"):
            self.reset_sweeps()
            return
        _, end = self.sweep_window
        for source, target in self.sweep_next.items():
            for order in feed.poll_new_orders(source):
                if order.action != "new" or order.order_type != "ioc" or not 40 <= order.volume <= 59:
                    continue
                stamp = order.timestamp
                if stamp is None:
                    continue
                stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
                signal = round(stamp.timestamp() * 1e9)
                if 0 <= now - signal < end and signal > self._sweep_times.get(target, -1):
                    self._sweep_times[target] = signal
                    self.sweep_signals += 1

    def _sweep_target(self, now):
        start, end = self.sweep_window
        active = ((stamp, iid) for iid, stamp in self._sweep_times.items() if start <= now - stamp < end)
        return max(active, default=(None, None))[1]

    def sweep_allows(self, iid, now):
        return self.sweep_window is None or iid == self._sweep_target(now)

    def opportunities(self, ctx):
        if self.final:
            return self._final_opportunities(ctx)
        if self.sweep_window is not None:
            self._poll_sweeps(ctx.ex, ctx.now)
            selected = self._sweep_target(ctx.now)
            if selected is None:
                return []
        out = []
        for iid, row in self.valuation.snapshot(ctx).items():
            if self.sweep_window is not None and iid != selected:
                continue
            ref, fair = row["reference"], row["fair"]
            if fair is None or row["tau"] <= 0 or ctx.defs[iid].paused or not self._fresh(ctx, ref):
                continue
            tick = ctx.tick(iid)
            delta = row["hedge_delta"]
            spread = ctx.best(ref, "ask", True)[0] - ctx.best(ref, "bid", True)[0]
            plans = [[(ref, delta)]] if abs(delta) >= 1e-8 else []
            bounds = getattr(ctx.defs[iid], "price_limit", None)
            for side, sign, opposite in (("bid", 1, "ask"), ("ask", -1, "bid")):
                credit = self.min_edge
                size = self.size
                hedge_cost = abs(delta) * spread / 2
                if self.dynamic or self.max_quote_sides is not None:
                    same_side_inventory = max(0, sign * ctx.pos.get(iid, 0))
                    credit += hedge_cost + self.skew * same_side_inventory
                    hedge_book_side = side if delta > 0 else opposite
                    if plans:
                        depth = ctx.best(ref, hedge_book_side, True)[1]
                        size = min(size, int(depth / abs(delta)))
                price = fair - sign * credit
                other = ctx.best(iid, opposite)
                if other:
                    price = sign * min(sign * price, sign * other[0] - tick)
                price = round_to_tick(price, tick, side == "ask")
                if self.max_quote_sides is not None:
                    # Preserve a good resting price, or improve the competing quote by at most one tick.
                    current = next((order for order in ctx.orders[iid].values() if order.side == side), None)
                    if current and sign * (price - current.price) >= -1e-9:
                        price = current.price
                    else:
                        same = ctx.best(iid, side, True)
                        if same:
                            price = sign * min(sign * price, sign * same[0] + tick)
                            price = round_to_tick(price, tick, side == "ask")
                if size and price > 0 and (bounds is None or bounds.min <= price <= bounds.max):
                    edge = sign * (fair - price) - (hedge_cost if self.max_quote_sides is not None else 0)
                    out.append(Opp(self.name, iid, side, price, size, edge, plans, "quote"))
        if self.sweep_window is not None and out:
            self.sweep_quote_passes += 1
        return out


class OptionTake(_OptionStrategy):
    """Take mispriced OB5X options using their same-expiry future as the hedge."""
    name = "option_take"

    def __init__(self, min_edge=0.25, size=5, max_age_ms=1000, rebalance_band=0.5,
                 max_size=None, large_edge=0.45, recheck_ms=None, cross_strike_size=None):
        super().__init__(min_edge, size, max_age_ms, rebalance_band)
        self.max_size = size if max_size is None else max_size
        if not isinstance(self.max_size, int) or self.max_size < size:
            raise ValueError("max_size must be an integer at least as large as size")
        if not math.isfinite(large_edge) or large_edge < min_edge and self.max_size > size:
            raise ValueError("large_edge must be finite and at least min_edge when increasing size")
        if recheck_ms is not None and (not math.isfinite(recheck_ms) or recheck_ms <= 0):
            raise ValueError("recheck_ms must be positive and finite")
        if cross_strike_size is not None and (
            type(cross_strike_size) is not int or cross_strike_size <= self.max_size
        ):
            raise ValueError("cross_strike_size must be an integer above max_size")
        self.large_edge = large_edge
        self.recheck_ns = None if recheck_ms is None else round(recheck_ms * 1e6)
        self.cross_strike_size = cross_strike_size

    def setup(self, defs):
        # Keep the reference definitions and select contracts by their metadata.
        super().setup({iid: d for iid, d in defs.items()
                       if _type(d) not in ("STOCK_OPTION", "INDEX_OPTION")
                       or (_type(d) == "INDEX_OPTION" and d.index_id == INDEX)})
        if self.cross_strike_size is None:
            return
        chains = defaultdict(list)
        for iid in self.valuation.sources:
            d = defs[iid]
            if d.strike is not None:
                chains[d.index_id, d.expiry, d.option_kind].append(iid)
        self.strike_peers = {
            iid: tuple(peer for peer in chain if defs[peer].strike != defs[iid].strike)
            for chain in chains.values() for iid in chain
        }

    def _cross_strike_confirms(self, ctx, iid, row, side, price):
        discount = math.exp(-row["rate"] * row["tau"])
        sign = 1 if side == "bid" else -1
        for peer in self.strike_peers.get(iid, ()):
            d = ctx.defs[peer]
            anchor = ctx.best(peer, side, True)
            if (not anchor or not math.isfinite(anchor[0]) or anchor[0] <= 0
                    or anchor[1] < self.size or d.paused or getattr(d, "expired", False)
                    or not self._fresh(ctx, peer)):
                continue
            gap = (d.strike - row["strike"]) * (1 if row["kind"] == "CALL" else -1)
            # A more valuable option exceeds its peer by zero to the discounted strike gap.
            adjustment = min(gap, 0) if side == "bid" else max(gap, 0)
            bound = anchor[0] + discount * adjustment
            if sign * (bound - price) >= ctx.tick(iid) - 1e-9:
                return True
        return False

    def _cross_strike_clip(self, ctx, iid, row, side, price, depth, bid, ask):
        size = self.cross_strike_size
        if depth < size or ask[0] - bid[0] > 2:
            return False
        if not self._cross_strike_confirms(ctx, iid, row, side, price):
            return False
        if __package__:
            from .option_valuation import option_value
        else:
            from option_valuation import option_value

        # Check the less favorable end of a ±10 volatility-point range.
        sign = 1 if side == "bid" else -1
        vol = max(0.01, row["volatility"] - sign * 0.10)
        greek = option_value(row["spot"], row["strike"], row["tau"], row["rate"], vol, row["kind"])
        carry = ctx.defs[row["reference"]].interest_rate
        discount = math.exp(-(self.valuation.default_rate if carry is None else carry) * row["tau"])
        delta = max(abs(row["hedge_delta"]), abs(greek.delta * discount))
        hedge_depth = (bid if sign * row["hedge_delta"] > 0 else ask)[1]
        return (hedge_depth >= math.ceil(delta * size)
                and sign * (greek.price - price) - delta * (ask[0] - bid[0]) / 2 >= 1.0)

    def _orders_at(self, ctx, iid, row, sides):
        out = []
        ref, fair, delta = row["reference"], row["fair"], row["hedge_delta"]
        if fair is None or row["tau"] <= 0 or ctx.defs[iid].paused or not self._fresh(ctx, ref):
            return out
        bid, ask = ctx.best(ref, "bid", True), ctx.best(ref, "ask", True)
        hedge_cost = abs(delta) * (ask[0] - bid[0]) / 2
        plans = [[(ref, delta)]] if abs(delta) >= 1e-8 else []
        bounds = getattr(ctx.defs[iid], "price_limit", None)
        for side in sides:
            sign, opposite = (1, "ask") if side == "bid" else (-1, "bid")
            best = ctx.best(iid, opposite, True)
            if not best:
                continue
            price, depth = best
            if price <= 0 or (bounds is not None and not bounds.min <= price <= bounds.max):
                continue
            edge = sign * (fair - price) - hedge_cost
            size = self.size
            hedge_depth = (bid if sign * delta > 0 else ask)[1]
            if self.max_size > size and edge >= self.large_edge and depth >= self.max_size \
                    and hedge_depth >= math.ceil(abs(delta) * self.max_size):
                size = self.max_size
            if (self.cross_strike_size is not None and edge >= self.large_edge
                    and self._cross_strike_clip(ctx, iid, row, side, price, depth, bid, ask)):
                size = self.cross_strike_size
            out.append(Opp(self.name, iid, side, price, min(size, depth), edge, plans))
        return out

    def opportunities(self, ctx):
        return [order for iid, row in self.valuation.snapshot(ctx).items()
                for order in self._orders_at(ctx, iid, row, ("bid", "ask"))]

    def recheck(self, opportunity, exchange, defs, now):
        iid = opportunity.instrument
        peers = self.strike_peers.get(iid, ()) if self.cross_strike_size is not None else ()
        ctx = Ctx(exchange, defs, [iid, *self.valuation.sources[iid], *peers], now)
        refreshed = self._orders_at(ctx, iid, self.valuation.mark(iid, ctx), (opportunity.side,))
        return refreshed[0] if refreshed else None


MODULES = {m.name: m for m in (DualArb, DualMM, StockFutures, EtfFutures, IndexBasket, PutCallParity, StockReversion, SmallMM,
                               FutMM, IdxMM, OptionMM, OptionTake, Bot625Taker,
                               FutBotTaker, StockMM)}


def _option_observer(defs, volatility):
    if __package__:
        from .option_valuation import OptionValuation
    else:
        from option_valuation import OptionValuation
    return OptionValuation(defs, volatility, R)


# Bandit floor levels per quoted instrument kind (both sides share one bandit)
BANDIT_LEVELS = {"STOCK_FUTURE": (0.10, 0.15, 0.20, 0.25, 0.30), "DUAL": (0.04, 0.06, 0.08, 0.10),
                 "INDEX_TRACKING_ETF": (0.03, 0.05, 0.07, 0.09), "INDEX_FUTURE": (0.10, 0.15, 0.20, 0.25),
                 "STOCK": (0.02, 0.03, 0.04, 0.05)}


class FloorBandit:
    """Discounted Gaussian Thompson sampling over floor levels (arms) for one instrument.
    Every scored epoch all arms' statistics decay by 0.5^(1/half_life), then the played arm adds its reward.
    Posterior per arm: one pseudo-observation at the pooled mean; variance = pooled reward variance / (n + 1).
    choose(): at most one level from the current one, never below min_i (moves up one level at a time when
    below it); explore=False takes the posterior mean instead of a sample."""

    def __init__(self, levels, start=None, half_life=10.0, seed=0):
        import random
        self.levels = tuple(levels)
        self.i = len(levels) // 2 if start is None else start
        self.g = 0.5 ** (1.0 / half_life)
        k = len(levels)
        self.n, self.s, self.ss = [0.0] * k, [0.0] * k, [0.0] * k
        self.rng = random.Random(seed)

    def update(self, i, r):
        for a in range(len(self.levels)):
            self.n[a] *= self.g
            self.s[a] *= self.g
            self.ss[a] *= self.g
        self.n[i] += 1
        self.s[i] += r
        self.ss[i] += r * r

    def choose(self, min_i=0, explore=True):
        k = len(self.levels)
        if self.i < min_i:
            self.i += 1
            return self.i
        cand = [a for a in (self.i - 1, self.i, self.i + 1) if min_i <= a < k]
        tot = sum(self.n)
        m0 = sum(self.s) / tot if tot > 0 else 0.0
        var = max(sum(self.ss) / tot - m0 * m0, 1e-9) if tot > 1 else 1e6
        best, best_v = self.i, None
        for a in cand:
            mean = (self.s[a] + m0) / (self.n[a] + 1)
            v = self.rng.gauss(mean, math.sqrt(var / (self.n[a] + 1))) if explore else mean
            if best_v is None or v > best_v or (v == best_v and a == self.i):
                best, best_v = a, v
        self.i = best
        return best


class FloorControl:
    """Epoch accounting for the quoted instruments and, with bandit=True, the floor bandits. Slow path only:
    the quoting code just reads module.floor[inst].

    Per epoch (epoch_s) and instrument: fills, lots, edge = sum((fair - price) * q) at fill, 5 s markout
    = sum((fair 5 s later - fair at fill) * q), hedge cost = delta lots of the fills * measured cost per
    hedged delta lot * hedged fraction (group band-hedge delta / group quote-fill delta), both discounted
    with the bandit's half-life. reward = (edge + markout - hedge cost) per minute. An epoch is scored
    markout_s after it ends. Rows go to .log (and epochs.csv in log_dir).
    Floor guardrail: never below the expected hedge cost per filled lot (cost per hedged lot * hedged
    fraction * delta per lot): with band-room sizing only a small part of the fills is ever hedged."""

    COLS = ["time_ns", "time_utc", "instrument", "level", "floor", "fills", "lots", "edge", "hedge_cost",
            "markout", "reward_per_min", "pct_best", "position", "explore"]

    def __init__(self, eng, modules, bandit=False, fixed_level=None, epoch_s=30.0, markout_s=5.0,
                 half_life=10.0, log_dir=None):
        self.eng, self.bandit_on = eng, bandit
        self.epoch_ns, self.markout_ns = int(epoch_s * 1e9), int(markout_s * 1e9)
        self.g = 0.5 ** (1.0 / half_life)
        self.mod = {i: m for m in modules for i in m.insts}
        self.bandits = {}
        for i, m in self.mod.items():
            t = _type(eng.defs[i])
            levels = BANDIT_LEVELS["DUAL" if i.endswith("_DUAL") else t]
            if fixed_level is not None:
                m.floor[i] = levels[min(fixed_level, len(levels) - 1)]
            if bandit:   # starts at the level nearest the module's configured floor
                start = min(range(len(levels)), key=lambda k: abs(levels[k] - m.floor[i]))
                self.bandits[i] = FloorBandit(levels, start=start, half_life=half_life, seed=hash(i) % 1000)
                m.floor[i] = levels[self.bandits[i].i]
        self.cost = defaultdict(float)       # group -> discounted hedge cost
        self.hedged = defaultdict(float)     # group -> discounted hedged delta lots (all hedges)
        self.band = defaultdict(float)       # group -> discounted band-hedge delta lots
        self.filled = defaultdict(float)     # group -> discounted quote-fill delta lots
        self._ep = defaultdict(float)        # current-epoch group sums: (group, key) -> value
        self._explore = {}
        self.cur = None                      # current epoch: {inst: record}
        self.end = None
        self.awaiting = deque()              # (end ns, records)
        self.pending = deque()               # (t, inst, q, fair at fill, record) waiting for the markout
        self.log = []
        self._csv = None
        if log_dir:
            import csv
            import os
            os.makedirs(log_dir, exist_ok=True)
            path = os.path.join(log_dir, "epochs.csv")
            new = not os.path.exists(path)
            self._f = open(path, "a", newline="", buffering=1)
            self._csv = csv.writer(self._f)
            if new:
                self._csv.writerow(self.COLS)

    def _new_epoch(self, now):
        self.end = now + self.epoch_ns
        self.cur = {i: dict(level=self.bandits[i].i if i in self.bandits else None, floor=m.floor[i], fills=0,
                            lots=0, edge=0.0, dlots=0.0, markout=0.0, best0=self._best(i), start=now,
                            explore=self._explore.get(i))
                    for i, m in self.mod.items()}

    def _best(self, inst):
        """(time at best summed over both sides, elapsed) so far, for the epoch's % best."""
        m = self.mod[inst]
        return (sum(v for (i, _, _), v in m.best_ns.items() if i == inst), sum(m.elapsed_ns.values()))

    def cost_per_dlot(self, group):
        return self.cost[group] / self.hedged[group] if self.hedged[group] > 0 else 0.0

    def hedged_frac(self, group):
        return min(1.0, self.band[group] / self.filled[group]) if self.filled[group] > 0 else 1.0

    # ---- events from the engine (fast path: only appends) ----
    def on_quote_fill(self, now, inst, q, price, fair, w):
        if self.cur is None or inst not in self.cur:
            return
        r = self.cur[inst]
        r["fills"] += 1
        r["lots"] += abs(q)
        r["edge"] += (fair - price) * q
        r["dlots"] += abs(q) * w
        self._ep[(self.eng._grp_of.get(inst), "filled")] += abs(q) * w
        self.pending.append((now, inst, q, fair, r))

    def on_hedge_fill(self, group, cost, dlots):
        self._ep[(group, "cost")] += cost
        self._ep[(group, "hedged")] += dlots

    def on_band(self, group, dlots):
        self._ep[(group, "band")] += dlots

    # ---- slow path ----
    def slow(self, now, ctx):
        while self.pending and self.pending[0][0] + self.markout_ns <= now:
            _, inst, q, f0, r = self.pending.popleft()
            f = self.eng.fair(inst, ctx, quote=True)
            if f is not None:
                r["markout"] += (f - f0) * q
        if self.cur is None:
            self._new_epoch(now)
            return
        if now >= self.end:
            for d in (self.cost, self.hedged, self.band, self.filled):
                for grp in d:
                    d[grp] *= self.g
            for (grp, key), v in self._ep.items():
                getattr(self, key)[grp] += v
            self._ep = defaultdict(float)
            closed = self.cur
            for i, r in closed.items():
                b1 = self._best(i)
                r["pct_best"] = 100.0 * (b1[0] - r["best0"][0]) / (2 * (b1[1] - r["best0"][1])) if b1[1] > r["best0"][1] else None
            self.awaiting.append((self.end, closed))
            self._choose(now)
            self._new_epoch(now)
        while self.awaiting and self.awaiting[0][0] + self.markout_ns <= now:
            self._score(*self.awaiting.popleft())

    def _choose(self, now):
        if not self.bandits:
            return
        pos = self.eng._positions()
        for i, b in self.bandits.items():
            grp = self.eng._grp_of.get(i)
            # expected hedge cost per filled lot of this instrument (the same estimate the reward uses)
            hc = self.cost_per_dlot(grp) * self.hedged_frac(grp) * self.eng._w(i, now)
            min_i = next((k for k, lv in enumerate(b.levels) if lv >= hc - 1e-12), len(b.levels) - 1)
            explore = abs(pos.get(i, 0)) <= 0.8 * self.eng.max_pos
            b.choose(min_i, explore)
            self.mod[i].floor[i] = b.levels[b.i]
            self._explore[i] = explore

    def _score(self, end, recs):
        pos = self.eng._positions()
        for i, r in recs.items():
            grp = self.eng._grp_of.get(i)
            hedge = r["dlots"] * self.cost_per_dlot(grp) * self.hedged_frac(grp)
            mins = (end - r["start"]) / 60e9
            reward = (r["edge"] + r["markout"] - hedge) / mins if mins > 0 else 0.0
            if i in self.bandits and r["level"] is not None:
                self.bandits[i].update(r["level"], reward)
            row = [end, _utc_str(end), i, r["level"], r["floor"], r["fills"], r["lots"], round(r["edge"], 4),
                   round(hedge, 4), round(r["markout"], 4), round(reward, 4),
                   None if r.get("pct_best") is None else round(r["pct_best"], 1), pos.get(i, 0), r.get("explore")]
            self.log.append(row)
            if self._csv is not None:
                self._csv.writerow(row)


def _utc_str(ns):
    from datetime import datetime
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# =========================================================================================
# Allocator
# =========================================================================================
# First-draft live defaults (from the busy-hours sweeps and 20-minute smoke tests; not tuned yet).
# small_mm is left out: it lost money in the smoke test. dual_mm is left out of the defaults (live 27 Nov:
# it uses ASML/ASML_DUAL capacity that the futures hedges earn more with); it still runs when named.
DEFAULT_MODULES = {
    "dual_arb": dict(min_edge=0.05),
    "dual_mm": dict(min_edge=0.08, skew=0.003, size=10),
    "stock_futures": dict(min_edge=0.10, exit_edge=0.0),
    "etf_futures": dict(min_edge=0.05),
    "index_basket": dict(min_edge=0.20),
    "pcp": dict(min_edge=0.20),
    # live (4 Dec review): SAP_DUAL quoted too, index futures hedge-only, floors at the bandit's lowest
    # levels for short rounds (the bandit only moves them up when the reward says so)
    "fut_mm": dict(base="ASML,SAP", min_edge=0.10, dual_edge=0.06, track=True, skew=0.002),
    "idx_mm": dict(etf_edge=0.03, fut_edge=0.15, skew=0.002, quote_futures=False),
}
# index_basket is off: on comp2 the OB5X futures sit 0.2-0.8 from the stock-based fair for hours (the
# makers' offset does not close within minutes), so it would keep trading the same persistent gap
DEFAULT_ON = ("dual_arb", "stock_futures", "etf_futures", "pcp")
MM_MODULES = ("fut_mm", "idx_mm", "stock_mm")
GROUP_MODULES = ("dual_arb", "dual_mm", "stock_futures", "fut_mm")   # their hedges live in the X/X_DUAL/X futures group


def _pair(v):
    """(lo, hi) from a tuple/list or a 'lo,hi' string (live runner --param); None stays None."""
    if v is None or v == "" or v is False:
        return None
    if isinstance(v, str):
        v = [float(x) for x in v.split(",")]
    return tuple(v)


class FVEngine:
    def __init__(self, modules=None, position_limit=30, max_actions_per_s=20, hedge_slack=0.05, unwind=1.0,
                 hedge_wait_ms=200, delta_limit=95, band=None, fair_sizes=None, idx_band=None, skew=None,
                 bandit=False, fixed_level=None, epoch_s=30.0, index_weights=None, log_dir=None,
                 keep_fill_log=False, idx_offset_hl=30.0, idx_room="band", idx_inv_skew=None, bandit_hl=10.0,
                 drop_duals="ASML_DUAL:8,SAP_DUAL:12", fair_drop_625=True, fair_source="books", risk_cap=85.0,
                 taker_stocks=None, taker_position_cap=None,
                 taker_arm_after_s=None, taker_request_reserve=0, taker_rank_value=False,
                 mu_uber_shared_cap=False, allow_live_sap_taker=False, taker_sndk_cap=None,
                 pltr_sndk_shared_cap=False, option_budget_per_s=None, timing=False, fast_taker=False,
                 taker_levels=None, taker_price_at_level=False,
                 option_quote=None, option_scores=None, option_floor=None, option_cap=200, option_min_score=0.5,
                 value_options=False, option_volatility=3.0, prioritize_actions=False, quote_action_reserve=0,
                 taker_strict=False, fut_requote_ticks=None, taker_pair_cap=None, taker_pair_rank=False,
                 mid_pass_taker=False, taker_order_feed=False, group_risk=False, fut_taker_duals=False,
                 fut_taker_etf=False, select_tiers=False, requote_delete_all=False, prepos=False, prepos_x=0.07,
                 prepos_stocks=None, prepos_cancel=0.03, prepos_trigger=0.05, prepos_taker_min_x=0.10,
                 stock_mm_req_per_s=5, stock_mm_skew=0.04, stock_mm_strict=True, stock_mm_taker_room=STOCK_MM_TAKER_ROOM,
                 taker_defer=True, fut_mm_pos_cap=0, fut_mm_sum_cap=0, stock_mm_stocks=None, stock_mm_queue=False):
        """modules: None (DEFAULT_MODULES), a comma-separated string of module names (with default
        params, e.g. "dual_arb,stock_futures" from the live runner's --param modules=...), a list of
        Module instances, or {module name: kwargs}.

        taker_stocks and taker_position_cap: enable a guarded 625-taker configuration explicitly.
        taker_arm_after_s overrides the taker's detection-only start. taker_request_reserve keeps
        rolling-second slots free of routine quotes. taker_rank_value reorders competing 625 takes
        among themselves by executable displayed lots and edge less 0.002 per lot.
        mu_uber_shared_cap enables the modeled shared ±95 limit for MU/UBER. Unconfirmed IOC
        volume remains reserved through hedge_wait_ms and needs a fresh execution-loop snapshot
        to expire. allow_live_sap_taker and taker_sndk_cap are separate live whitelist opt-ins.
        pltr_sndk_shared_cap: the fitted PLTR-SNDK limit (SHARED_LIMIT_PAIRS) instead of taker_sndk_cap and the
        precautionary SNDK cap on PLTR notices; enables SNDK live.
        option_budget_per_s: option_mm / option_take may use at most this many requests per rolling second, and
        none while 625-taker detections are waiting for budget (option hedges are not limited).
        timing: record the CPU time of each part of a pass and pass start -> first 625 IOC send (timing_summary()).
        taker_levels: the 625 taker's bandit arms X (comma list, e.g. "0.08,0.10,0.12"); also its minimum edge.
        taker_price_at_level: 625 IOCs priced at the detected level (see Bot625Taker.price_at_level).
        fast_taker: right after the fair update, before fills, hedges, other modules, quote ranking and logging,
        detect 625 opportunities on a context of the taker stocks only and send their IOCs (risk checks unchanged);
        the rest of the pass follows.
        A hedged-limit notice pauses the taker for settlement, then unquarantined stocks resume.
        Reported taker stocks have a temporary cap; unattributed notices temporarily cap all stocks.
        band: (lo, hi) group-delta band, e.g. (20, 50): the X group delta (X, X_DUAL, futures * exp(r tau))
        is left alone while |delta| <= hi; beyond it, it is hedged back to lo, spread over X / X_DUAL by
        their room. Without a band every residual >= 1 lot is hedged (per-fill hedges + reconciliation).
        idx_band: the same for the OB5X group (0.25 * ETF + futures * exp(r tau)), hedged in the ETF and
        the index futures by their delta room; default = band, else (40, 70). Needed by idx_mm.
        fair_sizes: {stock: bot sizes} for FairValue (default BOT_SIZES).
        skew: overrides the skew of fut_mm / idx_mm (quote shift per lot of group delta; 0 = off).
        bandit: floors of fut_mm / idx_mm chosen per instrument by a FloorBandit (see FloorControl);
        fixed_level k: every floor at level k of BANDIT_LEVELS instead (bandit off).
        epoch_s / bandit_hl: bandit epoch length and half-life in epochs (short rounds: 10 s / 6). The bandit
        starts at the level nearest each module's floor (fut_mm min_edge / dual_edge, idx_mm etf_edge).
        index_weights: raw OB5X weights overriding get_instruments (the sim has only estimates).
        log_dir: write epochs.csv (per epoch per quoted instrument), hedges.csv (every hedge sent),
        modules.csv (cumulative per-module stats, every epoch) and offsets.csv (index makers' pair mid vs the
        stock-based fair, every second; with idx_mm and idx_offset_hl set) there.
        keep_fill_log: keep every own fill with its fair in .fill_log (analysis; off live).
        idx_offset_hl: see FairValue (None: ETF / index futures fair from the stocks only; on comp2 that fair
        sits 0.3-0.5 from the index makers for minutes, the quotes go one-sided and hedging costs more than the edge).
        idx_inv_skew: (own, others) per 100 lots, or an 'own,others' string, e.g. '-0.067,-0.046' (see
        FairValue; needs idx_offset_hl). None = off.
        idx_room: 'hedge' = OB5X quotes may fill up to band hi plus the hedge legs' room (like the X group);
        'band' = only up to band hi, each quote on its own (the flow rebalances; IOC hedges on overshoot).
        drop_duals: 'INST:rate,...': with bot625_taker, cancel and stop quoting INST while the taker has sent
        >= rate IOCs/s over the last 5 s (its takes come first; a quote that cannot be requoted goes stale).
        fair_drop_625: stock fair (and everything built on it: futures, duals, index, hedge accounting) = mean of
        the non-625 bots' pair mids; the 625 bot's quotes are noise around it (experiments/bot625_offfair.py:
        sd 0.09-0.16, the 625 bot closes the gap, the others do not move). False = median of all bots (before 5 Dec).
        fair_source: 'books' = the bots' quotes inferred from aggregated books + trade ticks (BookBots; all the live
        client gives); 'orders' = the per-order feed (offline only: SimExchange(order_feed=True)).
        taker_strict (live22): the 625 taker gets every request it can use, quotes the rest. While a 625 detection
        waits for budget in this pass, no quote insert, amend or requote goes out (withdrawals still do); otherwise
        routine quote actions leave max(taker_request_reserve, 625 IOCs sent in the last second) rolling slots and
        one slot of the 250 ms burst window free.
        fut_requote_ticks: fut_mm (ASML futures, duals) keeps a resting quote until its reference moved this many
        ticks (default 0.5) or a competitor is at or better than it.
        taker_pair_cap: own-position cap of the 625 taker in the shared-limit pair stocks (MU/UBER, PLTR/SNDK)
        instead of taker_position_cap; the pair value limit (MU_UBER_LIMIT) still applies to the combination.
        taker_pair_rank: among competing 625 takes, those that move their pair value towards 0 go first.
        select_tiers: request selector. Tier 1 hedges and tier 2 IOC takes go before tier 3 quote updates (the
        pass order); within tier 2 the 625 and futures-bot IOCs rank by displayed value x the taker's fill rate
        (EWMA); within tier 3 quote updates rank by the instrument's EWMA realised edge per quote request (seed
        0.4, half-life 60 s, 20 pseudo-requests), removals first.
        requote_delete_all: a two-sided requote of a futures/dual/ETF quote pair sends one delete_orders for the
        instrument instead of two deletes (3 requests instead of 4); only when our two quotes are its only orders.
        fut_taker_duals / fut_taker_etf: the fut_bot_taker module (FutBotTaker) also picks off the ASML_DUAL/SAP_DUAL
        100/150-lot bots / the OB5X_ETF 500/750-lot bots (default: the ASML futures only).
        taker_order_feed: the 625 taker also detects from the per-order feed (live: --order-feed): a new 625-lot limit
        order X from the bots' fair -> IOC at its price for min(remaining, room), once per order id; the
        aggregated-book detector stays as the fallback and skips levels of an order already taken ('dup').
        mid_pass_taker: live, re-run the fast 625 path before hedges and before quote maintenance when a feed
        message arrived during the pass (a 625 quote then waits for less than the rest of the pass)."""
        self.band = _pair(band)
        self.risk_cap = risk_cap      # bot625_taker: cap on an index constituent's exchange-side hedged delta
        self.idx_band = _pair(idx_band) or self.band or (40.0, 70.0)
        self.skew = skew
        self.bandit, self.fixed_level, self.epoch_s, self.bandit_hl = bandit, fixed_level, epoch_s, bandit_hl
        self.index_weights = index_weights
        self.log_dir = log_dir
        self.fill_log = [] if keep_fill_log else None
        self.ctl = None
        self._hedge_csv = self._mod_csv = self._off_csv = None
        self.idx_room = idx_room
        inv = _pair(idx_inv_skew)
        self.fair = FairValue(fair_sizes, idx_offset_hl, None if inv is None else (inv[0] / 100, inv[1] / 100),
                              fair_drop_625, fair_source)
        self.value_options = value_options
        self.option_volatility = option_volatility
        self.option_valuation = None
        self.prioritize_actions = prioritize_actions
        self.taker_strict = taker_strict
        self._taker_waiting = False          # this pass: a 625 detection was skipped for budget
        self.fut_requote_ticks = fut_requote_ticks
        self.taker_pair_cap = taker_pair_cap
        self.taker_pair_rank = taker_pair_rank
        self.mid_pass_taker = mid_pass_taker
        self.taker_order_feed = taker_order_feed
        self._lat_pending = deque()          # (write after wall ns, row, (stock, 625 side, price), trigger)
        self._lat_csv = None                 # live: ioc_latency.csv (one row per 625 IOC)
        self._lat_path = None
        self._budget_first = {}              # (stock, side, price) -> first ns it was skipped for budget
        self._pass_wall = self._detect_wall = None
        if type(quote_action_reserve) is not int or quote_action_reserve < 0:
            raise ValueError("quote_action_reserve must be a nonnegative integer")
        self.quote_action_reserve = min(quote_action_reserve, max(0, max_actions_per_s - 2))
        self._ctx = None
        self._pc = None
        if modules is None:
            modules = {k: DEFAULT_MODULES[k] for k in DEFAULT_ON}
        if isinstance(modules, str):
            modules = {k: DEFAULT_MODULES.get(k, {}) for k in modules.split(",") if k}
        if isinstance(modules, dict):
            modules = [MODULES[k](**(v or {})) for k, v in modules.items()]
        if option_quote is not None and type(option_quote) is not bool:
            raise ValueError("option_quote must be true or false")
        if type(group_risk) is not bool:
            raise ValueError("group_risk must be true or false")
        # group_risk: the final option quoter's group risk controls (working orders + hedge debt in the worst-case
        # ASML/OB5X delta, 85 admission cap, buffer to 90) without its quotes unless option_quote=true
        risk_only = group_risk and option_quote is not True
        if risk_only:
            option_quote = True
        self.final_options = option_quote is True
        if option_quote is False:
            modules = [m for m in modules if not isinstance(m, OptionMM)]
        elif self.final_options:
            maker = next((m for m in modules if isinstance(m, OptionMM)), None)
            if maker is None:
                maker = OptionMM()
                modules = [*modules, maker]
            if not option_scores:
                raise ValueError("final option quoting requires a measured option_scores JSON file")
            maker.configure_final(option_scores, option_floor, option_cap, option_min_score)
            self.final_options = any(maker.request_score(iid) > option_min_score for iid in maker.scores)
            if not self.final_options:
                if risk_only:
                    raise ValueError("group_risk needs an option_scores profile with a qualifying contract")
                modules = [m for m in modules if m is not maker]
            elif risk_only:
                maker.opportunities = lambda ctx: []      # risk controls only: the maker never quotes
        self._final_delta = {}
        self._final_option_deltas = {}
        self.modules = modules
        self.taker_position_cap = taker_position_cap
        if taker_sndk_cap is not None and (type(taker_sndk_cap) is not int or not 1 <= taker_sndk_cap <= 45):
            raise ValueError("taker_sndk_cap must be an integer from 1 to 45")
        self.taker_sndk_cap = taker_sndk_cap
        self.allow_live_sap_taker = allow_live_sap_taker
        self.mu_uber_shared_cap = mu_uber_shared_cap
        self.pltr_sndk_shared_cap = pltr_sndk_shared_cap
        self._shared_pair = {}               # stock -> (primary, linked, beta) of its modelled shared limit
        self.option_budget_per_s = option_budget_per_s
        self._timing = defaultdict(list) if timing else None
        self.fast_taker = fast_taker
        self._fast_names = None
        self._pass_t0 = None
        self._option_sent = deque()
        self._option_insts = set()
        self._taker_starved_until = 0        # a 625 detection was skipped for budget: options wait
        self._taker_risk_stocks = ()
        self._taker_pending = _TakerPending()
        self._taker_risk_snapshot = None
        self.taker_stocks = (tuple(s.strip() for s in taker_stocks.split(",") if s.strip())
                             if isinstance(taker_stocks, str) else taker_stocks)
        if (type(taker_request_reserve) is not int or taker_request_reserve < 0
                or taker_request_reserve >= max(1, max_actions_per_s)):
            raise ValueError("taker_request_reserve must be a nonnegative integer below max_actions_per_s")
        self.taker_request_reserve = taker_request_reserve
        self.taker_rank_value = taker_rank_value
        self.select_tiers, self.requote_delete_all = bool(select_tiers), bool(requote_delete_all)
        # prepos: bot625_preposition (Preposition) resting orders ahead of the 625 bot's next sweep; the 625 taker
        # then takes only residuals >= prepos_taker_min_x from fair in those stocks
        if type(prepos) is not bool:
            raise ValueError("prepos must be true or false")
        self.prepos = Preposition(prepos_x, prepos_stocks, prepos_cancel, prepos_trigger) if prepos else None
        self.prepos_taker_min_x = float(prepos_taker_min_x)
        # stock_mm: live26 defaults; live27 = live25 behaviour (8 req/s, skew 0.02, live25 requote rule, no reserve)
        self.stock_mm_taker_room = int(stock_mm_taker_room)
        self.taker_defer = bool(taker_defer)          # False: live25 (no taker-priority deferral)
        # fut_mm on the ASML futures: no quote side that would take |position| above fut_mm_pos_cap per future
        # or |sum of the futures| above fut_mm_sum_cap (0 = off); hedging is unaffected
        self.fut_mm_pos_cap, self.fut_mm_sum_cap = int(fut_mm_pos_cap), int(fut_mm_sum_cap)
        for m in self.modules:
            if m.name == "stock_mm":
                m.max_req_per_s, m.inv_skew, m.strict = int(stock_mm_req_per_s), float(stock_mm_skew), bool(stock_mm_strict)
                if stock_mm_stocks is not None:
                    m.stocks_arg = stock_mm_stocks
                m.queue = bool(stock_mm_queue)
        self._smm_extra = {}                  # (inst, side) -> stock_mm's second order at the quote's price (queue mode)
        self._qv_edge, self._qv_req, self._qv_t = defaultdict(float), defaultdict(float), None
        self._index_deltas = {}
        self._asml_csv, self._asml_next = None, 0
        self._req = defaultdict(int)          # (module, instrument) -> requests sent (requests.csv every minute)
        self._req_csv, self._req_next = None, 0
        self._fast, self._fast_fills = None, {}   # live --fast-path: guard.FastPath, fills of its undrained IOCs
        if taker_arm_after_s is not None and (not math.isfinite(taker_arm_after_s) or taker_arm_after_s < 0):
            raise ValueError("taker_arm_after_s must be finite and nonnegative")
        if self.taker_stocks is not None:
            for module in self.modules:
                if module.name == Bot625Taker.name:
                    module.stocks_arg = self.taker_stocks
        if taker_levels is not None or taker_price_at_level:
            levels = (tuple(float(x) for x in str(taker_levels).split(",")) if taker_levels is not None else None)
            for module in self.modules:
                if module.name == Bot625Taker.name:
                    if levels is not None:
                        module.LEVELS = tuple(sorted(levels))
                    module.price_at_level = bool(taker_price_at_level)
        for module in self.modules:
            if module.name == FutBotTaker.name:
                module.duals, module.etf = bool(fut_taker_duals), bool(fut_taker_etf)
        # the per-order feed is read by the 625 taker (taker_order_feed) and the futures-bot taker
        self._order_feed_on = taker_order_feed or any(m.name == FutBotTaker.name for m in self.modules)
        if taker_order_feed:
            for module in self.modules:
                if module.name == Bot625Taker.name:
                    module.order_feed = True
        if fut_requote_ticks is not None:
            for module in self.modules:
                if module.name == "fut_mm":
                    module.requote_ticks = float(fut_requote_ticks)
        if taker_arm_after_s is not None:
            for module in self.modules:
                if module.name == Bot625Taker.name:
                    module.arm_ns = int(taker_arm_after_s * 1e9)
                    module.armed = module.arm_ns == 0
                    module.arm_at = None
        self._option_strategies = {m.name: m for m in modules if isinstance(m, _OptionStrategy)}
        self.option_mm = self._option_strategies.get("option_mm")
        self._option_hedge_targets = {}
        self.stock_reversion = next((m for m in modules if isinstance(m, StockReversion)), None)
        self.max_pos = position_limit
        self.budget = max_actions_per_s
        self.slack = hedge_slack
        self.unwind = unwind
        self.hedge_wait_ns = int(hedge_wait_ms * 1e6)
        self.delta_limit = delta_limit     # cap on stocks alone in their delta group (TSLA, NVDA, AAPL):
                                           # |delta| >= 100 for 10 s is a penalty and nothing offsets them
        self._sent = _CountingDeque()
        self._recent_quote_flow = defaultdict(lambda: deque(maxlen=256))
        self._quote_opportunity_value = 0.0
        self.owed = defaultdict(float)       # instrument -> lots still to trade for hedges (signed)
        self._take_plans = {}                # order id -> (module, plans) for orders whose fills need hedging
        self._hedge_ids = {}                 # hedge order id -> instrument
        self._inflight = {}                  # instrument -> (order id, sent ns) of the last hedge IOC
        self._quotes = {}                    # (instrument, side) -> order id
        self._quote_px = {}                  # quote order id -> price (the order update may not be in yet)
        self._hedged_exposure = None
        self._quote_left = {}                # quote order id -> lots not yet filled (a fully filled quote is gone,
                                             # even before its order update; it must not block its own hedge)
        self._hold = {}                      # (instrument, side) -> ns until which we do not quote it
        self._foreign = defaultdict(float)   # group-leg lots owed for other modules' hedges (index, pcp)
        self._resid_since = {}               # group -> (first ns a residual delta was seen)
        self.defs = None
        self.stats = defaultdict(lambda: defaultdict(float))   # module -> counters
        self.drop_duals = {}
        for item in (drop_duals.split(",") if isinstance(drop_duals, str) else drop_duals or ()):
            if not item:
                continue
            k, v = item.split(":") if isinstance(item, str) else item
            self.drop_duals[k] = float(v)
        self._taker_sent = deque()           # bot625_taker IOC send times (last 5 s)
        self._taker_breaches_seen = 0
        self._taker_pause_until = 0
        self._taker_cap_until = {}         # stock, or None for unattributed notices -> cap deadline
        self._taker_last_report = {}
        self._taker_ioc_until = {}           # stock -> time to allow its last IOC fill to settle

    # ---- bookkeeping ----
    def _setup(self, exchange):
        if not hasattr(exchange, "sim_time_ns") and any(m.name == Bot625Taker.name for m in self.modules):
            allowed = (set(Bot625Taker.STOCKS) - {"SNDK"}) | {"AAPL"}   # AAPL: index stock like TSLA / NVDA
            if self.taker_sndk_cap is not None or self.pltr_sndk_shared_cap:
                allowed.add("SNDK")
            if self.allow_live_sap_taker:
                allowed.add("SAP")
            if (not self.taker_stocks or not set(self.taker_stocks) <= allowed
                    or not isinstance(self.taker_position_cap, int)
                    or not 1 <= self.taker_position_cap <= HEDGED_LIMIT
                    or not hasattr(exchange, "hedged_reports_since")):
                raise ValueError("live bot625_taker requires a guarded stock list and explicit position cap; "
                                 "SAP and SNDK require their own opt-ins")
        self.defs = exchange.get_instruments()
        for m in self.modules:
            if isinstance(m, _OptionStrategy):
                m.volatility = self.option_volatility
            m.setup(self.defs)
        if self._option_strategies:
            observer = self.option_mm or next(iter(self._option_strategies.values()))
            self.option_valuation = observer.valuation
        elif self.value_options:
            self.option_valuation = _option_observer(self.defs, self.option_volatility)
        self.names = sorted({n for m in self.modules for n in m.inputs})
        # delta groups: stock X, X_DUAL (delta 1) and the futures on X (delta exp(r*tau)), if a group module runs
        self.groups = {}
        if any(m.name in GROUP_MODULES for m in self.modules):
            for b in self.names:
                if _type(self.defs[b]) != "STOCK" or b.endswith("_DUAL"):
                    continue
                stocks = [h for h in (b, b + "_DUAL") if h in self.names]
                futs = [n for n in self.names if _type(self.defs[n]) == "STOCK_FUTURE"
                        and self.defs[n].base_instrument_id == b]
                if len(stocks) + len(futs) > 1:
                    self.groups[b] = (stocks, futs)
        # OB5X group for idx_mm: ETF (delta mult per lot) and index futures (exp(r tau)); all are hedge legs
        if any(m.name == "idx_mm" for m in self.modules):
            if any(m.name in ("etf_futures", "index_basket") for m in self.modules):
                raise ValueError("idx_mm cannot run with etf_futures / index_basket: they trade the same "
                                 "instruments with per-fill hedges outside the OB5X band")
            legs = [n for n in self.names if _type(self.defs[n]) == "INDEX_TRACKING_ETF"] + \
                   sorted(n for n in self.names if _type(self.defs[n]) == "INDEX_FUTURE")
            self.groups[INDEX] = (legs, [])
        if self.final_options:
            if not all(g in self.groups and self._band_of(g) for g in ("ASML", INDEX)):
                raise ValueError("final option quoting requires ASML and OB5X groups with hedge bands")
            self.option_mm.valuation.competition = True
        self._stock_leg = {h: b for b, (st, _) in self.groups.items() for h in st if b != INDEX}
        self._grp_of = {i: b for b, (st, fu) in self.groups.items() for i in st + fu}
        self._solo = {n for n in self.names if _type(self.defs[n]) == "STOCK" and not n.endswith("_DUAL")
                      and n not in self._stock_leg and n + "_DUAL" not in self.defs}
        mm = [m for m in self.modules if isinstance(m, _CompMM)]
        if self.skew is not None:
            for m in mm:
                m.skew = self.skew
        needed = {"ASML"} | {b for m in mm for b in getattr(m, "bases", ()) if b in self.defs} \
            | ({INDEX, *_index_weights(self.defs)} if any(m.name == "idx_mm" for m in mm) else set())
        taker = [s for m in self.modules if type(m) is Bot625Taker for s in m.stocks]
        needed |= {s for m in self.modules if m.name == StockMM.name for s in m.insts}
        self.fair.setup(self.defs, needed | set(taker), self.index_weights, ages=taker)
        self._mods = {m.name: m for m in self.modules}
        self._option_insts = {n for n, d in self.defs.items() if _type(d) in ("STOCK_OPTION", "INDEX_OPTION")}
        taker = self._mods.get(Bot625Taker.name)
        if taker is not None:
            if self.mu_uber_shared_cap and not set(MU_UBER_STOCKS) <= set(taker.stocks):
                raise ValueError("mu_uber_shared_cap requires both MU and UBER")
            if self.pltr_sndk_shared_cap and not {"PLTR", "SNDK"} <= set(taker.stocks):
                raise ValueError("pltr_sndk_shared_cap requires both PLTR and SNDK")
            risk_stocks = list(MU_UBER_STOCKS) if self.mu_uber_shared_cap else []
            pairs = (["MU"] if self.mu_uber_shared_cap else []) + (["PLTR"] if self.pltr_sndk_shared_cap else [])
            for primary in pairs:
                linked, beta = SHARED_LIMIT_PAIRS[primary]
                for stock in (primary, linked):
                    self._shared_pair[stock] = (primary, linked, beta)
                    if stock not in risk_stocks:
                        risk_stocks.append(stock)
            if self.taker_sndk_cap is not None and "SNDK" in taker.stocks and "SNDK" not in risk_stocks:
                risk_stocks.append("SNDK")
            self._taker_risk_stocks = tuple(risk_stocks)
            if risk_stocks and self.taker_position_cap is None:
                raise ValueError("guarded taker limits require taker_position_cap")
            allowed = {"dual_arb", "stock_futures", "fut_mm", "idx_mm", "option_mm", "option_take", Bot625Taker.name,
                       FutBotTaker.name, StockMM.name}   # stock_mm sizes by the taker's pair room (_queue_quotes)   # futures / duals / ETF only, never the guarded standalone stocks
            if risk_stocks and (any(m.name not in allowed for m in self.modules)
                                or any(s in self._grp_of for s in risk_stocks)):
                raise ValueError("guarded taker limits require standalone stocks and the supported modules")
            if risk_stocks and not hasattr(exchange, "taker_execution_snapshot") and not hasattr(exchange, "sim_time_ns"):
                raise ValueError("guarded taker limits require an execution snapshot")
        self._slow_mods = [m for m in self.modules if hasattr(m, "slow")]
        self._stock_mm = self._mods.get(StockMM.name)
        self._stock_mm_insts = set(self._stock_mm.insts) if self._stock_mm else set()
        self._stock_mm_sent = deque()
        if self._stock_mm is not None:
            pp = self.prepos
            self._stock_mm.blocked = (lambda i, sd: i in pp.cur and pp.cur[i]["side"] == sd) if pp else (lambda i, sd: False)
            self._stock_mm.quote_ids = _QuoteIds(self)
        self._asml_next = 0
        if self.prepos is not None:
            taker = self._mods.get(Bot625Taker.name)
            self.prepos.setup(self.defs)
            if taker is None or not set(self.prepos.stocks) <= set(taker.stocks):
                raise ValueError("prepos needs bot625_taker on every preposition stock (its 625 feed, fair, room)")
            pp = self.prepos
            taker.on_new = lambda s, side, px: pp.on_625(s, side, px, self.fair.bots_fair(s), now_ns(self._ex))
            taker.min_x = {s: self.prepos_taker_min_x for s in pp.stocks}
            self._mods[pp.name] = pp
            self._slow_mods.append(pp)
            if self.log_dir:
                import os
                os.makedirs(self.log_dir, exist_ok=True)
                pp.open_log(self.log_dir)
        if mm:
            self.ctl = FloorControl(self, mm, bandit=self.bandit, fixed_level=self.fixed_level,
                                    epoch_s=self.epoch_s, half_life=self.bandit_hl, log_dir=self.log_dir)
        if self.log_dir:
            import csv
            import os
            os.makedirs(self.log_dir, exist_ok=True)

            def open_csv(name, header):
                path = os.path.join(self.log_dir, name)
                new = not os.path.exists(path)
                w = csv.writer(open(path, "a", newline="", buffering=1))
                if new:
                    w.writerow(header)
                return w
            self._hedge_csv = open_csv("hedges.csv", ["time_ns", "group", "instrument", "side", "volume", "price"])
            columns = ["time_ns", "key", "fills", "lots", "edge", "cost"]
            if "option_take" in self._option_strategies:
                columns.extend(("takes", "repriced_takes", "stale_takes_skipped", "large_takes"))
            self._mod_csv = open_csv("modules.csv", columns)
            if not hasattr(exchange, "sim_time_ns") and Bot625Taker.name in self._mods:
                self._lat_csv = open_csv("ioc_latency.csv", [
                    "send_ns", "stock", "side", "size", "book_exch_ns", "book_recv_ns", "trigger_exch_ns",
                    "trigger_recv_ns", "pass_start_ns", "detect_ns", "reply_ns", "budget_wait_ns", "path", "success",
                    "trigger", "order_exch_ns", "order_seen_ns", "book_seen_ns"])
            for m in self.modules:
                if hasattr(m, "open_log"):
                    m.open_log(self.log_dir)
            if INDEX in self.groups and self.fair.offset_hl is not None:
                self._off_csv = open_csv("offsets.csv", ["time_ns", "instrument", "maker_mid", "stock_fair",
                                                         "offset", "offset_ewma", "maker_inv"])

    def _limit(self, inst):
        return min(self.max_pos, self.delta_limit) if inst in self._solo else self.max_pos

    def _band_of(self, b):
        return self.idx_band if b == INDEX else self.band

    def _group_delta(self, b, now):
        """Net delta of our own group trades: positions + owed hedges (times delta per lot), minus other
        modules' hedges in the stock legs."""
        legs, others = self.groups[b]
        pos = self._positions()
        d = self._final_delta.get(b, 0.0) - sum(self._foreign[h] for h in legs if h in self._stock_leg)
        for i in legs + others:
            d += self._w(i, now) * (pos.get(i, 0) + self.owed.get(i, 0.0))
        targets = ([self._option_hedge_targets] if self.prioritize_actions
                   else [m._hedge_targets for m in self._option_strategies.values()])
        for target in targets:
            d -= sum(self._w(i, now) * lots for i, lots in target.items()
                     if i in legs or i in others)
        return d

    def _reconcile_groups(self, now):
        """Safety net: a group delta of >= 1 lot that lasts longer than hedge_wait (refused or missed
        hedge, partial fill) is owed on the stock leg with the most capacity.
        With a band: beyond band hi, hedge back to lo, split over the hedge legs by their delta room."""
        for b, (stocks, futs) in self.groups.items():
            if any(now - self._inflight[h][1] < self.hedge_wait_ns for h in stocks + futs if h in self._inflight):
                self._resid_since.pop(b, None)
                continue
            d = self._group_delta(b, now)
            band = self._band_of(b)
            if band:
                lo, hi = band
                if abs(d) <= hi:
                    continue
                amt = d - math.copysign(lo, d)            # > 0: sell delta
                side = "ask" if amt > 0 else "bid"
                caps = {h: max(0.0, self._capacity(h, side)) * self._w(h, now) for h in stocks}
                tot = sum(caps.values())
                if tot <= 0 and self.final_options and b == "ASML":
                    caps = {h: max(0.0, self._capacity(h, side)) * self._w(h, now) for h in futs}
                    tot = sum(caps.values())
                if tot <= 0:
                    continue
                amt = math.copysign(min(abs(amt), tot), amt)
                if self.prioritize_actions and b != INDEX:
                    # The stock and dual have equal delta per lot, so compare executable prices directly.
                    hedge_ctx = Ctx(self._ex, self.defs, caps, now)
                    touch = "bid" if side == "ask" else "ask"
                    legs = [(quote[0], min(caps[h], quote[1] * self._w(h, now)), h) for h in caps
                            if caps[h] and (quote := hedge_ctx.best(h, touch, True))]
                    remaining = abs(amt)
                    for _, depth, h in sorted(legs, reverse=side == "ask"):
                        size = min(depth, remaining)
                        self.owed[h] -= math.copysign(size / self._w(h, now), amt)
                        remaining -= size
                    amt = math.copysign(abs(amt) - remaining, amt)
                    if not amt:
                        continue
                else:
                    for h in caps:
                        self.owed[h] -= amt * caps[h] / tot / self._w(h, now)
                self.stats["band"]["hedges"] += 1
                self.stats["band"]["lots"] += abs(amt)
                self.stats["band_" + b]["lots"] += abs(amt)
                if self.ctl is not None:
                    self.ctl.on_band(b, abs(amt))
                continue
            if b == INDEX:
                continue
            if abs(d) < 1:
                self._resid_since.pop(b, None)
                continue
            first = self._resid_since.setdefault(b, now)
            if now - first < self.hedge_wait_ns:
                continue
            side = "ask" if d > 0 else "bid"
            h = max(stocks, key=lambda x: self._capacity(x, side))
            self.owed[h] -= round(d)
            self.stats["reconcile"]["lots"] += abs(round(d))
            self._resid_since.pop(b, None)

    def _w(self, inst, now):
        """Delta per lot within its group: exp(r tau) for a future, the multiplier for the ETF, 1 for a
        stock or dual. Also the price change per unit of the underlying (used for the quote skew)."""
        d = self.defs[inst]
        t = _type(d)
        if t == "INDEX_TRACKING_ETF":
            return d.etf_multiplier
        if t not in ("STOCK_FUTURE", "INDEX_FUTURE"):
            return 1.0
        exp = d.expiry if d.expiry.tzinfo else d.expiry.replace(tzinfo=timezone.utc)
        return math.exp(R * (exp.timestamp() - now / 1e9) / (365 * 86400))

    def _band_room(self, inst, side, now):
        """Lots of a band quote that can fill without the group delta passing band_hi plus all the
        hedge room left in the hedge legs, counting our other band quotes on the same side as filled."""
        b = self._grp_of.get(inst)
        band = self._band_of(b) if b is not None else None
        if not band:
            return float("inf")
        stocks, futs = self.groups[b]
        sgn = 1 if side == "bid" else -1
        if b == INDEX and self.idx_room == "band":
            return max(0.0, band[1] - sgn * self._group_delta(b, now)) / self._w(inst, now)
        hedge_side = "ask" if side == "bid" else "bid"
        cap = sum(max(0.0, self._capacity(h, hedge_side)) * self._w(h, now) for h in stocks)
        pending = 0.0
        for i2 in stocks + futs:
            if i2 != inst:
                pending += getattr(self, "_batch_new", {}).get((i2, side), 0) * self._w(i2, now)
            oid = self._quotes.get((i2, side))
            if i2 != inst and oid is not None:
                o = self._ex.get_outstanding_orders(i2).get(oid)
                if o is not None:
                    pending += o.volume * self._w(i2, now)
        room = cap + band[1] - sgn * self._group_delta(b, now) - pending
        return max(0.0, room) / self._w(inst, now)

    def _used(self, now):
        while self._sent and self._sent[0] <= now - 1_000_000_000:
            self._sent.popleft()
        n = len(self._sent)
        ra = getattr(self._ex, "rate_available", None)   # behind the guard: never plan what it would refuse
        if ra is not None:
            n = max(n, self.budget - ra())
        return n

    def _send(self, exchange, fn, *args, **kw):
        self._sent.append(now_ns(exchange))
        self._pc = None
        return fn(*args, **kw)

    def _count_option_requests(self, mark):
        now = now_ns(self._ex)
        for _ in range(self._sent.total - mark):
            self._option_sent.append(now)

    def _option_budget(self, now):
        """Requests option_mm / option_take may still send now: the idle budget only, at most
        option_budget_per_s per rolling second and none while 625 detections wait for budget."""
        if self.option_budget_per_s is None:
            return self.budget
        if now < self._taker_starved_until:
            return 0
        while self._option_sent and self._option_sent[0] <= now - 1_000_000_000:
            self._option_sent.popleft()
        return self.option_budget_per_s - len(self._option_sent)

    def _routine_quote_room(self, now, actions=1):
        reserve = self.taker_request_reserve
        if self.taker_strict:
            if self._taker_waiting:
                return False
            reserve = max(reserve, sum(1 for t in self._taker_sent if t > now - 1_000_000_000))
            available = getattr(self._ex, "rate_available", None)    # behind the guard: burst window included
            if available is not None and available() < actions + 1:
                return False
        if not reserve:
            return True
        if self._used(now) + actions > self.budget:
            return False
        rolling = getattr(self._ex, "rolling_rate_available", None)
        available = self.budget - len(self._sent)
        if rolling is not None:
            available = min(available, rolling())
        return available >= reserve + actions

    def _positions(self):
        """get_positions(), cached within a pass; dropped after every order action and fill check."""
        if self._pc is None:
            self._pc = self._ex.get_positions()
        return self._pc

    def _process_fills(self, exchange, names):
        self._pc = None
        now = now_ns(exchange)
        for n in names:
            for tr in exchange.poll_new_trades(n):
                q = tr.volume if tr.side == "bid" else -tr.volume
                mm = tr.order_id in self._hedge_ids or self._take_plans.get(tr.order_id, ("",))[0] in MM_MODULES
                f = self.fair(n, self._ctx, quote=mm) if self._ctx is not None else None
                if tr.order_id in self._hedge_ids:
                    self.owed[n] -= q
                    if self._inflight.get(n, (None,))[0] == tr.order_id:
                        del self._inflight[n]
                    grp = self._grp_of.get(n)
                    if f is not None and grp is not None:   # hedge cost vs fair (> 0: paid)
                        st = self.stats["hedge_" + grp]
                        st["fills"] += 1
                        st["lots"] += abs(q)
                        st["cost"] += (tr.price - f) * q
                        if self.ctl is not None:
                            self.ctl.on_hedge_fill(grp, (tr.price - f) * q, abs(q) * self._w(n, now))
                    if self.fill_log is not None:
                        self.fill_log.append((now, n, "hedge", q, tr.price, f))
                elif tr.order_id in self._take_plans:
                    self._take_fill(n, tr, q, f, now)
                elif self._fast is not None:   # maybe a fast-path IOC whose reply the engine has not drained yet
                    self._fast_fills.setdefault(tr.order_id, []).append((n, tr, q))
                    if len(self._fast_fills) > 500:
                        self._fast_fills.pop(next(iter(self._fast_fills)))

    def _take_fill(self, n, tr, q, f, now):
        """A fill of one of our take / quote orders (in _take_plans)."""
        if tr.order_id in self._quote_left:
            self._quote_left[tr.order_id] -= tr.volume
            if self._quote_left[tr.order_id] <= 0:
                self._quote_left.pop(tr.order_id)
                self._quote_px.pop(tr.order_id, None)
        module, plans, group = self._take_plans[tr.order_id]
        options = self._option_strategies.get(module)
        self.stats[module]["fills"] += 1
        self.stats[module]["lots"] += abs(q)
        if options:
            mark = options.valuation.rows.get(n)
            f = mark["fair"] if mark else None
        if f is not None:   # edge captured vs fair, per lot (sell above / buy below fair)
            self.stats[module]["edge_lots"] += (f - tr.price) * q
            if module in MM_MODULES:
                self._qv_edge[n] += (f - tr.price) * q
            if self.ctl is not None and module in MM_MODULES:
                self.ctl.on_quote_fill(now, n, q, tr.price, f, self._w(n, now))
        if self.fill_log is not None:
            self.fill_log.append((now, n, module, q, tr.price, f))
        cb = getattr(self._mods.get(module), "on_fill", None)
        if cb is not None:
            cb(tr.order_id, q, tr.price, now)
        if module == StockMM.name:
            self._mods[module].record_fill(now, n, q, tr.price, tr.order_id)
        if options:
            options.record_fill(n, q, plans)
            if self.final_options and options is self.option_mm:
                options.count_fill(tr.order_id, q, tr.price, f)
        elif module == "stock_reversion":
            self.stock_reversion.record_fill(n, q, tr.price)
        elif plans:
            self._assign_hedge(q, plans, group, module)

    def _assign_hedge(self, q, plans, group=False, module=None):
        """Owe -q*ratio on the first plan whose legs all have capacity; else on the first plan.
        group (single-leg plans): futures legs first, each only up to the lots that bring that position
        towards 0 (calendar netting); the rest goes to the stock leg with most capacity, overflowing to the next."""
        if group:
            left = abs(q)
            sgn = 1 if q > 0 else -1                 # hedge trades -sgn * r per lot
            side = "ask" if sgn > 0 else "bid"
            futs = [p[0] for p in plans if p[0][0] not in self._stock_leg]
            # stock legs in price order (as the module ranked them), overflowing to the next when full;
            # capacity-first routing cost ~7k on the tune window (hedges in the wider X_DUAL)
            stocks = [p[0] for p in plans if p[0][0] in self._stock_leg]
            for h, r in futs + stocks:
                if left <= 1e-9:
                    break
                room = self._capacity(h, side)
                if h not in self._stock_leg:
                    room = min(room, sgn * (self._positions().get(h, 0) + self.owed.get(h, 0.0)))
                n = min(left, max(0.0, room) / r)
                if n > 0:
                    self.owed[h] -= sgn * n * r
                    left -= n
            if left > 1e-9 and stocks:   # no capacity anywhere: owe it on the leg with most room
                h, r = max(stocks, key=lambda hr: self._capacity(hr[0], side))
                self.owed[h] -= sgn * left * r
            return
        for plan in plans:
            if all(self._capacity(h, "bid" if -q * r > 0 else "ask") >= abs(q * r) for h, r in plan):
                break
        else:
            plan = plans[0]
        for h, r in plan:
            self.owed[h] -= q * r
            if module not in GROUP_MODULES and h in self._stock_leg:
                self._foreign[h] -= q * r

    def _capacity(self, inst, side, replacing_quote=False):
        """Lots that can still be added on 'side' with the worst case (position + owed hedges + open
        orders on that side) within the limit. replacing_quote: leave out our quote on that side (only
        when sizing that quote itself, which gets replaced; a take must count it, it stays)."""
        owed = self.owed.get(inst, 0.0)   # worst case: owed hedges count only when they add to this side
        pos = self._positions().get(inst, 0) + (max(owed, 0.0) if side == "bid" else min(owed, 0.0))
        quote = self._quotes.get((inst, side)) if replacing_quote else None
        open_vol = sum(o.volume for oid, o in self._ex.get_outstanding_orders(inst).items()
                       if o.side == side and oid != quote)
        lim = self._limit(inst)
        return lim - pos - open_vol if side == "bid" else lim + pos - open_vol

    def _option_hedge_room(self, inst, side):
        """Hedge room an option order may reserve after working orders and hedge debt."""
        room = self._capacity(inst, side)
        if inst == "OB5X_ETF" or _type(self.defs[inst]) == "STOCK":
            sign = 1 if side == "bid" else -1
            owed = max(0, sign * self.owed.get(inst, 0.0))
            room = min(room, self._exposure().room(inst, side, 2 * self.max_pos) - owed)
        return max(0, room)

    def _option_quote_hedges(self):
        """Hedge lots reserved by working option quotes, including pending book acknowledgments."""
        for key, oid in self._quotes.items():
            module, plans, _ = self._take_plans[oid]
            if module != "option_mm" or not plans:
                continue
            order = self._ex.get_outstanding_orders(key[0]).get(oid)
            volume = order.volume if order is not None else self._quote_left.get(oid, 0)
            hedge, ratio = plans[0][0]
            side = "ask" if (ratio > 0) == (key[1] == "bid") else "bid"
            yield key, hedge, side, volume * abs(ratio)

    def _hedge_price(self, ctx, inst, side):
        q = ctx.best(inst, "ask" if side == "bid" else "bid")
        if not q:
            return None
        t = ctx.tick(inst)
        return round_to_tick(q[0] + self.slack, t, True) if side == "bid" else round_to_tick(q[0] - self.slack, t, False)

    def on_reconnect(self, exchange):
        """Called by the guard after a reconnect (fresh client). Order ids we tracked may be gone; resting
        orders we still have are untracked and removed by the orphan sweep. If the account came back empty
        (exchange restart), hedges owed for the old positions must not be sent."""
        self._quotes.clear()
        self._quote_px.clear()
        self._quote_left.clear()
        self._inflight.clear()
        if self.prepos is not None:
            self.prepos.pred.clear()
            for s in list(self.prepos.cur):
                self.prepos.end(s, "reconnect", now_ns(exchange))
        self._hold.clear()
        self._pc = None
        if self.fair.bb is not None:             # a fresh client: no book diff across the gap (cold start)
            self.fair.bb.prev.clear()
            self.fair._seen_book.clear()
        self._recent_quote_flow.clear()
        if self.stock_reversion:
            self.stock_reversion.reference.clear()
            positions = exchange.get_positions()
            self.stock_reversion.inventory = {iid: state for iid, state in self.stock_reversion.inventory.items()
                                              if positions.get(iid, 0) == state[0]}
        if self.option_mm:
            self.option_mm.reset_sweeps()
            if self.final_options:
                self.option_mm._quote_anchor.clear()
                self.option_mm.futures_offset.clear()
                self.option_mm.future_bots = None
                self.option_mm.future_books.clear()
        if not any(exchange.get_positions().values()):
            self.owed.clear()
            self._final_delta.clear()
            self._final_option_deltas.clear()
            self._option_hedge_targets.clear()
            self._foreign.clear()
            self._resid_since.clear()
            for strategy in self._option_strategies.values():
                strategy._positions.clear()
                strategy._deltas.clear()
                strategy._hedge_targets.clear()

    def shutdown_option_deltas(self, exchange, positions):
        """Value actual open positions, including options filled by put-call parity."""
        defs = exchange.get_instruments()
        active = {iid: lots for iid, lots in positions.items()
                  if lots and iid in defs and _type(defs[iid]) in ("STOCK_OPTION", "INDEX_OPTION")}
        if not active:
            return {}
        valuation = _option_observer(defs, self.option_volatility)
        inputs = set(active).union(ref for iid in active for ref in valuation.sources[iid])
        ctx = Ctx(exchange, defs, inputs, now_ns(exchange))
        deltas = {}
        for iid, lots in active.items():
            definition = defs[iid]
            group = definition.base_instrument_id or definition.index_id or definition.instrument_group
            previous = deltas.get(group, 0.0)
            mark = valuation.mark(iid, ctx)["delta"]
            deltas[group] = previous + lots * mark if previous is not None and mark is not None else None
        return deltas

    @property
    def shutdown_flatten_instruments(self):
        return getattr(self.stock_reversion, "inputs", ())

    def _attach_option_reference(self, ctx):
        sources = {iid for refs in self.option_mm.valuation.sources.values() for iid in refs}
        ctx.option_reference = {iid: self.option_mm.reference(ctx, iid, self.fair) for iid in sources}.get

    def _final_risk(self, ctx):
        """Use actual account positions for admission, including working orders and hedge debt."""
        if not hasattr(ctx, "option_reference"):
            self._attach_option_reference(ctx)
        rows = self.option_mm.valuation.snapshot(ctx)
        weights = {inst: (group, self._w(inst, ctx.now), False)
                   for group in ("ASML", INDEX) for legs in self.groups[group] for inst in legs}
        weights.update({inst: (row["underlying"], row["delta"], True)
                        for inst, row in rows.items() if row["underlying"] in ("ASML", INDEX)})
        orders = defaultdict(int)
        for inst in weights:
            current = ctx.orders.get(inst, {})
            for order in current.values():
                orders[inst, order.side] += order.volume
            for side in ("bid", "ask"):
                oid = self._quotes.get((inst, side))
                if oid is not None and oid not in current:
                    orders[inst, side] += self._quote_left.get(oid, 0)
        return _OptionGroupRisk(weights, ctx.pos, orders, self.owed, self.option_mm.cap)

    def _update_option_hedges(self, ctx):
        if self.final_options:
            self._attach_option_reference(ctx)
            net = defaultdict(float)
            for inst, row in self.option_mm.valuation.snapshot(ctx).items():
                lots = ctx.pos.get(inst, 0)
                if not lots:
                    continue
                weight = row["delta"]
                if weight is not None:
                    self._final_option_deltas[inst] = weight
                elif inst in self._final_option_deltas:
                    weight = self._final_option_deltas[inst]
                if weight is not None:
                    net[row["underlying"]] += lots * weight
            # The existing 40/70 group band hedges the net delta. Per-fill option
            # hedge targets would count the same exposure a second time.
            self._final_delta = dict(net)
            return
        if not self.prioritize_actions:
            for strategy in self._option_strategies.values():
                for ref, adjustment in strategy.hedge_adjustments(ctx):
                    self.owed[ref] += adjustment
            return
        net = defaultdict(float)
        for strategy in self._option_strategies.values():
            for ref, delta in strategy.hedge_exposure(ctx).items():
                net[ref] += delta
        band = min(m.rebalance_band for m in self._option_strategies.values())
        for ref, adjustment in _delta_changes(net, self._option_hedge_targets, band):
            self.owed[ref] += adjustment

    # ---- main ----
    def _lap(self, name):
        """timing: CPU time since the previous lap of this pass, under name."""
        t = time.perf_counter_ns()
        self._timing[name].append(t - self._lap_t)
        self._lap_t = t

    def timing_summary(self):
        if not self._timing:
            return None
        out = {}
        total = sum(sum(v) for k, v in self._timing.items() if not k.startswith("@"))
        for k, v in sorted(self._timing.items()):
            v = sorted(v)
            q = lambda f: round(v[min(len(v) - 1, int(f * len(v)))] / 1e3, 1)
            out[k] = dict(n=len(v), mean_us=round(sum(v) / len(v) / 1e3, 1), p50_us=q(.5), p99_us=q(.99),
                          share=None if k.startswith("@") else round(sum(v) / total, 3))
        return out

    def on_tick(self, exchange):
        if self._timing is not None:
            self._pass_t0 = self._lap_t = time.perf_counter_ns()
            self._ioc_lapped = False
        self._ex = exchange
        self._pc = None
        self._taker_risk_snapshot = None
        self._taker_waiting = False
        if self._lat_csv is not None:
            self._pass_wall, self._lat_path = time.time_ns(), "fast"
        if self.defs is None:
            self._setup(exchange)
            self._fast = getattr(exchange, "fast", None)
            if self._fast is not None:
                for m in self.modules:
                    if isinstance(m, Bot625Taker):
                        m.fast_sent = self._fast.sent_oids
        if self._fast is not None:
            self._fast_drain(exchange)
        now = now_ns(exchange)
        if self.taker_position_cap is not None and Bot625Taker.name in self._mods:
            self._update_taker_recovery(now)
        if self.option_valuation is not None and not self._option_strategies:
            observer = self.option_valuation
            observer.snapshot(Ctx(exchange, self.defs, observer.inputs, now))
        if self._timing is not None:
            self._lap("recovery")
        if self.fair.update(exchange, now) is False:
            return
        if self._timing is not None:
            self._lap("fair")
        fast = self.fast_taker and Bot625Taker.name in self._mods
        if fast:
            self._hedged_exposure = None
            self._fast_takes(exchange, now)
            if self._timing is not None:
                self._lap("fast_taker")
        self._process_fills(exchange, self.names)
        if self._timing is not None:
            self._lap("fills")
        if self._option_strategies:
            ctx = Ctx(exchange, self.defs, self.names, now)
            self._update_option_hedges(ctx)
            self._reconcile_groups(now)
        else:
            self._reconcile_groups(now)
            ctx = Ctx(exchange, self.defs, self.names, now)
        ctx.fv = lambda iid, c=ctx: self.fair(iid, c, quote=True)     # quoting modules (fut_mm, idx_mm)
        ctx.fv_stock = lambda iid, c=ctx: self.fair(iid, c)
        gd = {}

        def gdelta(iid):   # group delta, once per pass
            b = self._grp_of.get(iid)
            if b is None:
                return 0.0
            if b not in gd:
                gd[b] = self._group_delta(b, now)
            return gd[b]
        ctx.gdelta = gdelta
        ctx.w = lambda iid: self._w(iid, now)
        ctx.fv_bots = self.fair.bots_fair                                       # bot625_taker
        ctx.in_group = lambda iid: iid in self._grp_of
        ctx.taker_room = lambda iid, side: min(self._taker_room(iid, side, gdelta),
                                               self._taker_trial_room(iid, side))
        ctx.order_events = getattr(exchange, "poll_new_order_events", None) if self._order_feed_on else None
        ctx.quote_age = lambda iid, side, px: self.fair.quote_age_ms(iid, side, px, now)
        ctx.quote_src = lambda iid, side, px: self.fair.bb.src(iid, side, px) if self.fair.bb is not None else None
        self._ctx = ctx
        if not fast:
            self._hedged_exposure = None     # the fast path's keeps its IOC reservations for this pass
        if self._timing is not None:
            self._lap("groups_ctx")
        if fast and self.mid_pass_taker:
            self._mid_pass_takes(exchange)
        self._send_hedges(exchange, ctx, now)
        if self._timing is not None:
            self._lap("hedges")
            opps = []
            for m in self.modules:
                if m is not self.option_mm and not (fast and m.name == Bot625Taker.name):
                    opps += m.opportunities(ctx)
                    self._lap("detect_" + m.name)
        elif fast and self.mid_pass_taker:     # pending 625 events are checked between modules too
            opps = []
            for m in self.modules:
                if m is not self.option_mm and m.name != Bot625Taker.name:
                    opps += m.opportunities(ctx)
                    self._mid_pass_takes(exchange)
        else:
            opps = [o for m in self.modules if m is not self.option_mm and not (fast and m.name == Bot625Taker.name)
                    for o in m.opportunities(ctx)]
        if self._lat_csv is not None and not fast:
            self._detect_wall, self._lat_path = time.time_ns(), "pass"
        quotes = [o for o in opps if o.kind == "quote"]
        option_quotes = []
        used = self._used(now_ns(exchange)) if self.prioritize_actions else None
        if self.prioritize_actions:
            if self.option_mm and self.option_mm.sweep_window is None:
                option_quotes = self.option_mm.opportunities(ctx)
            self._observe_quote_flow(exchange, quotes + option_quotes, ctx.now)
            initial_quotes = self._select_quotes(ctx, quotes + option_quotes)
            self._quote_opportunity_value = max((self._quote_value(ctx, o, for_update=True)
                                                 for o in initial_quotes), default=0.0)
        if self._timing is not None:
            self._lap("rank_quotes_pre")
        self._takes(exchange, ctx, [o for o in opps if o.kind == "take"])
        if self._timing is not None:
            self._lap("takes")
        if self.prepos is not None:      # after the IOCs, before quote updates
            self._preposition(exchange, ctx)
        quote_ctx = ctx
        if self.prioritize_actions:
            if self._used(now_ns(exchange)) != used:
                quote_ctx = Ctx(exchange, self.defs, self.names, now_ns(exchange))
            if self.option_mm and (quote_ctx is not ctx or self.option_mm.sweep_window is not None):
                if self.final_options:
                    self._attach_option_reference(quote_ctx)
                option_quotes = self.option_mm.opportunities(quote_ctx)
            quotes = self._select_quotes(quote_ctx, quotes + option_quotes)
        elif self.option_mm:
            names = self.names if self.final_options else self.option_mm.inputs
            quote_ctx = Ctx(exchange, self.defs, names, now_ns(exchange))
            if self.final_options:
                self._attach_option_reference(quote_ctx)
            quotes.extend(self.option_mm.opportunities(quote_ctx))
            if self.option_mm.max_quote_sides is not None:
                self._observe_quote_flow(exchange, quotes, quote_ctx.now)
                quotes = self._select_quotes(quote_ctx, quotes)
        if self._timing is not None:
            self._lap("rank_quotes_post")
        if fast and self.mid_pass_taker:
            self._mid_pass_takes(exchange)
        self._maintain_quotes(exchange, quote_ctx, quotes)
        if self._timing is not None:
            self._lap("quotes")
        if self._fast is not None:
            self._fast_publish(ctx)
        self._slow(now, ctx)
        if self._timing is not None:
            self._lap("slow")
            self._timing["@pass_total"].append(time.perf_counter_ns() - self._pass_t0)

    # ---- bot625_preposition ----
    def _defer_for_taker(self, now, need):
        """prepos / stock_mm leave the last 3 requests of the rolling second to the taker while one of its
        detections is waiting for budget (this pass, or within TAKER_STARVED_NS of it)."""
        if not self.taker_defer or not (self._taker_waiting or now < self._taker_starved_until):
            return False
        if self._used(now) + need > self.budget - 3:
            self.stats["taker_priority"]["deferred"] += 1
            return True
        return False

    def _prepos_room(self, ctx, s, side):
        """Lots a preposition order may rest: the same authority as the taker's IOCs (position + every working
        order within the limit, the taker's trial / pair / per_underlying room, the hedged exposure)."""
        self._taker_risk_snapshot = None
        r = int(max(0, min(self._capacity(s, side), ctx.taker_room(s, side))))
        return self._exposure().room(s, side, r) if r else 0

    def _preposition(self, exchange, ctx):
        pp, st = self.prepos, self.stats[Preposition.name]
        if not self._mods[Bot625Taker.name].order_feed or ctx.order_events is None:
            pp.book_events(ctx)
        now = now_ns(exchange)
        batch, inserts = None, []
        mark = self._sent.total
        try:
            self._preposition_stocks(exchange, ctx, pp, st, now, inserts, [batch])
        finally:
            self._req[(Preposition.name, "*")] += self._sent.total - mark

    def _preposition_stocks(self, exchange, ctx, pp, st, now, inserts, holder):
        batch = holder[0]
        for s in pp.stocks:
            r = pp.cur.get(s)
            if r is not None and r["oid"] not in exchange.get_outstanding_orders(s):
                pp.end(s, "filled" if r["filled"] >= r["size"] else "gone", now)
                r = None
            pred = pp.pred.get(s)
            f = ctx.fv_bots(s)
            if pred is None or f is None:
                continue
            side, t_ev, placed = pred
            why = None
            if r is not None:
                moved = (r["fair"] - f) if r["side"] == "bid" else (f - r["fair"])
                if r["side"] == side and moved <= pp.cancel + 1e-9:
                    continue                     # keep it; a partial fill keeps the rest
                why = "next625" if r["side"] != side else "fair_move"
            elif placed or now - t_ev > pp.max_wait_ns:
                continue
            qid = self._quotes.get((s, side))
            pull = qid is not None and self._take_plans.get(qid, ("",))[0] == StockMM.name
            xid = self._smm_extra.get((s, side)) if pull else None
            need = 1 + (r is not None) + pull + (xid is not None)
            if self._used(now) + need > self.budget or self._defer_for_taker(now, need):
                st["budget_skips"] += 1
                continue
            if batch is None:
                batch = self._batch(exchange)
            if r is not None:
                self._sent.append(now)
                batch.delete(s, order_id=r["oid"])
                pp.end(s, why, now)
                st["deletes_" + why] += 1
            if pull:
                self._sent.append(now)               # stock_mm never quotes a side where prepos rests
                batch.delete(s, order_id=qid)
                self._quotes.pop((s, side), None)
                st["pulled_stock_mm"] += 1
                if xid is not None:
                    self._sent.append(now)
                    batch.delete(s, order_id=xid)
                    self._smm_extra.pop((s, side), None)
            t = ctx.tick(s)
            px = round_to_tick(f - pp.x, t, False) if side == "bid" else round_to_tick(f + pp.x, t, True)
            size = self._prepos_room(ctx, s, side)
            if size < pp.min_size:
                st["room_skips"] += 1
                continue
            if self._own_cross(exchange, s, side, px):
                st["self_trade_skips"] += 1
                continue
            self._exposure().reserve(s, side, size)
            self._sent.append(now)
            self._pc = None
            pp.pred[s] = (side, t_ev, True)
            inserts.append((s, side, px, size, f, t_ev, batch.insert(s, price=px, volume=size, side=side,
                                                                      order_type="limit")))
        if batch is None:
            return
        batch.flush()
        self._pc = None
        self._taker_risk_snapshot = None
        for s, side, px, size, f, t_ev, p in inserts:
            res = p.result()
            if not res.success:
                st["refused"] += 1
                continue
            st["placed"] += 1
            st["placed_lots"] += size
            self._take_plans[res.order_id] = (Preposition.name, [], None)
            pp.cur[s] = dict(oid=res.order_id, stock=s, side=side, price=px, size=size, fair=f, t=now, event=t_ev,
                             filled=0, notional=0.0)

    # ---- the network-thread fast path (guard.FastPath, live --fast-path) ----
    def _fast_room(self, ctx, module, s, side, risk):
        """Lots one IOC may take now: the same caps as _takes (position limit with working orders, taker
        room: band / per_underlying / pair / recovery, hedged exposure, option-aware group risk)."""
        r = self._capacity(s, side)
        if module.name == Bot625Taker.name:
            r = min(r, ctx.taker_room(s, side))
        r = int(max(0, r))
        if r and (s == "OB5X_ETF" or _type(self.defs[s]) == "STOCK"):
            r = self._exposure().room(s, side, r)
        if r and risk is not None and s in risk.weights:
            r = risk.room(s, side, r)
        return max(0, int(r))

    def _fast_publish(self, ctx):
        """Fair limits and room per instrument for the fast path; its own IOCs still undrained (seq <= the
        published seq) are subtracted here, later ones by the fast path."""
        fast = self._fast
        seq, inflight = fast.inflight_upto()
        risk = self._final_risk(ctx) if self.final_options else None
        snap = {}
        for name, fair_of in ((Bot625Taker.name, ctx.fv_bots), (FutBotTaker.name, ctx.fv_stock)):
            m = self._mods.get(name)
            if m is None or not m.armed or (name == Bot625Taker.name and not m.order_feed):
                continue
            for s in m.stocks:
                f = fair_of(s)
                if f is None:
                    continue
                d = ((ctx.gdelta(s) if ctx.in_group(s) else ctx.pos.get(s, 0)) if name == Bot625Taker.name
                     else ctx.gdelta(s) * ctx.w(s))
                fs, x, tick = f - m.skew * d, m.x[s], ctx.tick(s)
                rooms = [self._fast_room(ctx, m, s, side, risk) - inflight.get((s, side), 0) for side in ("bid", "ask")]
                sizes = (625,) if name == Bot625Taker.name else m.sizes[s]
                snap[s] = (sizes, round_to_tick(fs - x, tick, False), round_to_tick(fs + x, tick, True),
                           rooms[0], rooms[1], f, x, name)
        fast.publish(snap, seq)

    def _fast_drain(self, exchange):
        """Register the fast path's replied IOCs like our own: taker record, fills, IOC reservation, logs."""
        recs = self._fast.drain()
        if not recs:
            return
        now = now_ns(exchange)
        for r in recs:
            name, inst, side, size, px = r["module"], r["inst"], r["side"], r["size"], r["price"]
            m = self._mods.get(name)
            if m is None:
                continue
            self._sent.append(r["send"])
            o = Opp(name, inst, side, px, size, (r["fair"] - px) if side == "bid" else (px - r["fair"]), [], "take")
            o.meta = dict(fair=r["fair"], x=r["x"], best=px, vol=r["bot_vol"], src="fast", age=None, oid=r["bot_oid"],
                          trigger="fast")
            t = m.track.get(r["bot_oid"])
            if t is not None:
                t["sent"] = True
            if r["ok"]:
                oid = r["oid"]
                self._take_plans[oid] = (name, [], False)
                m.on_sent(oid, o, size, now)
                self.stats[name]["takes"] += 1
                self.stats[name]["fast_takes"] += 1
                self.stats[name]["edge_sum"] += o.edge
                if name == Bot625Taker.name:
                    self._taker_sent.append(now)
                    if self.taker_position_cap is not None:
                        self._taker_ioc_until[inst] = now + self.hedge_wait_ns
                    if inst in self._taker_risk_stocks:
                        self._taker_risk_snapshot = None
                        self._taker_pending.reserve(inst, side, size, oid, now + self.hedge_wait_ns,
                                                    replied_ns=r["reply"], sent_ns=r["send"])
                for n, tr, q in self._fast_fills.pop(oid, ()):
                    self._take_fill(n, tr, q, self.fair(n, self._ctx) if self._ctx is not None else None, now)
            else:
                m.on_skip(o, f"refused: {r['err']}"[:80], now)
            if self._lat_csv is not None:
                try:
                    exch = r["exch"]
                    self._lat_csv.writerow([r["send"], inst, side, size, None, None, exch, r["seen"], None, r["seen"],
                                            r["reply"], None, "net", int(bool(r["ok"])), "fast", exch, r["seen"], None])
                except Exception as exc:      # live-only instrumentation must never stop trading
                    self._lat_csv = None
                    print(f"[fv_engine] ioc_latency.csv off: {exc!r}", file=sys.stderr, flush=True)

    def _fast_takes(self, exchange, now):
        """The reaction path: 625 detection on the taker stocks' books only, then the usual sizing and risk
        checks (_takes), then the IOCs. Everything else in the pass comes after."""
        taker = self._mods[Bot625Taker.name]
        if self._fast_names is None:
            self._fast_names = list(dict.fromkeys(list(taker.stocks) + [n for n in ("OB5X_ETF",) if n in self.defs]))
        ctx = Ctx(exchange, self.defs, self._fast_names, now)
        gd = {}

        def gdelta(iid):
            b = self._grp_of.get(iid)
            if b is None:
                return 0.0
            if b not in gd:
                gd[b] = self._group_delta(b, now)
            return gd[b]
        ctx.gdelta = gdelta
        ctx.w = lambda iid: self._w(iid, now)
        ctx.fv_bots = self.fair.bots_fair
        ctx.in_group = lambda iid: iid in self._grp_of
        ctx.taker_room = lambda iid, side: min(self._taker_room(iid, side, gdelta), self._taker_trial_room(iid, side))
        ctx.order_events = getattr(exchange, "poll_new_order_events", None) if self._order_feed_on else None
        ctx.quote_age = lambda iid, side, px: self.fair.quote_age_ms(iid, side, px, now)
        ctx.quote_src = lambda iid, side, px: self.fair.bb.src(iid, side, px) if self.fair.bb is not None else None
        ctx.fv = lambda iid, c=ctx: self.fair(iid, c, quote=True)
        ctx.fv_stock = lambda iid, c=ctx: self.fair(iid, c)
        opps = taker.opportunities(ctx)
        if self._lat_csv is not None:
            self._detect_wall = time.time_ns()
        if opps:
            self._takes(exchange, ctx, opps)

    def _mid_pass_takes(self, exchange):
        """Live: a feed message arrived during this pass: run the fast 625 path again on the fresh books."""
        pending = getattr(exchange, "feed_pending", None)
        if pending is None or not pending():
            return
        now = now_ns(exchange)
        if self.fair.update(exchange, now) is False:
            return
        self._taker_risk_snapshot = None
        if self._lat_csv is not None:
            self._pass_wall, self._lat_path = time.time_ns(), "mid"
        self.stats["mid_pass_taker"]["checks"] += 1
        self._fast_takes(exchange, now)

    def _update_taker_recovery(self, now):
        reports_since = getattr(self._ex, "hedged_reports_since", None)
        if reports_since is None:
            return
        reports = reports_since(self._taker_breaches_seen)
        if reports:
            eligible = set(self._mods[Bot625Taker.name].stocks)
            self._taker_breaches_seen += len(reports)
            self._taker_pause_until = now + self.hedge_wait_ns
            self._ex.log_taker_recovery("taker_cooldown",
                                       f"{len(reports)} notice(s); settlement pause {self.hedge_wait_ns / 1e6:g}ms")
            for received, reported in reports:
                recognized = reported & self.defs.keys()
                stocks = recognized & eligible
                if "PLTR" in recognized and self.taker_sndk_cap is not None and "SNDK" in self._taker_risk_stocks:
                    stocks.add("SNDK")      # precautionary (no model): the fitted pair limit replaces it
                if recognized and not stocks:
                    self._ex.log_taker_recovery("taker_notice",
                                               f"recognized non-taker: {','.join(sorted(recognized))}; settlement only")
                    continue
                received = now if received is None else min(received, now)
                for stock in sorted(stocks) or [None]:
                    previous = self._taker_last_report.get(stock)
                    repeat = previous is not None and 0 <= received - previous <= TAKER_REPEAT_NS
                    cap_ns = TAKER_REPEAT_NS if repeat else TAKER_CAP_NS
                    deadline = max(self._taker_cap_until.get(stock, 0), self._taker_pause_until + cap_ns)
                    self._taker_last_report[stock] = received
                    self._taker_cap_until[stock] = deadline
                    if stock == "SNDK" and stock not in recognized:
                        label = "PLTR report; precautionary SNDK cap"
                    else:
                        label = f"reported stock {stock}" if stock is not None else "unattributed; all taker stocks"
                    cap = self._taker_cap(stock) if stock else min(self.taker_position_cap, TAKER_RECOVERY_CAP)
                    self._ex.log_taker_recovery("taker_cap", f"{label}; cap {cap} until {deadline} ns")
        elif self._taker_pause_until and now >= self._taker_pause_until:
            self._taker_pause_until = 0
            self._ex.log_taker_recovery("taker_resume", "settlement complete; temporary caps still apply")
        for stock, deadline in list(self._taker_cap_until.items()):
            if now >= deadline:
                del self._taker_cap_until[stock]
                label = f"reported stock {stock}" if stock is not None else "unattributed; all taker stocks"
                self._ex.log_taker_recovery("taker_cap_released", label)

    def _taker_cap(self, inst):
        cap = self.taker_position_cap
        if self.taker_pair_cap is not None and inst in self._shared_pair:
            cap = min(self.taker_pair_cap, self.max_pos)     # the pair value limit still binds the combination
        if inst == "SNDK" and self.taker_sndk_cap is not None:
            sndk = self.taker_sndk_cap // 2 if inst in self._taker_cap_until else self.taker_sndk_cap
            cap = min(cap, sndk)
        if inst in self._taker_cap_until or None in self._taker_cap_until:
            cap = min(cap, TAKER_RECOVERY_CAP)
        return cap

    def _read_taker_risk(self):
        stocks = self._taker_risk_stocks
        reader = getattr(self._ex, "taker_execution_snapshot", None)
        if reader is not None:
            snapshot = reader(stocks, self._taker_pending.needs_trades())
            if snapshot is None:
                self._taker_pending.snapshot_misses += 1
                return None
            stamp, positions, working, books, trades = snapshot
        else:  # standalone SimExchange returns only after positions and fills settle
            stamp = now_ns(self._ex)
            positions = self._ex.get_positions()
            working = {s: self._ex.get_outstanding_orders(s) for s in stocks}
            books = {s: self._ex.get_last_price_book(s) for s in stocks}
            trades = {}
        log = getattr(self._ex, "log_taker_recovery", None)
        bounds = self._taker_pending.bounds(positions, working, trades, stamp, log)
        return bounds, books

    def _taker_trial_room(self, inst, side, refresh_risk=False):
        if inst not in self._taker_risk_stocks:
            return self._taker_recovery_room(inst, side)
        if refresh_risk or self._taker_risk_snapshot is None:
            self._taker_risk_snapshot = self._read_taker_risk()
        room = self._taker_recovery_room(inst, side)
        if room <= 0 or self._taker_risk_snapshot is None:
            return 0
        bounds, books = self._taker_risk_snapshot
        direction = 2 if side == "bid" else 1
        sign = 1 if side == "bid" else -1
        cap = self._taker_cap(inst)
        if abs(bounds[inst][0]) > cap:
            cap = 0  # an over-cap position can only reduce to flat
        room = min(room, max(0, cap - sign * bounds[inst][direction]))
        pair = self._shared_pair.get(inst)
        if pair is None or room <= 0:
            return room
        primary, linked, beta = pair
        primary_mid, linked_mid = _taker_book_mid(books[primary]), _taker_book_mid(books[linked])
        if primary_mid is None or linked_mid is None:
            return 0
        weight = beta * linked_mid / primary_mid
        worst = bounds[primary][direction] + weight * bounds[linked][direction]
        coefficient = 1.0 if inst == primary else weight
        return min(room, max(0, math.floor((MU_UBER_LIMIT - sign * worst) / coefficient + 1e-9)))

    def _taker_recovery_room(self, inst, side):
        if self.taker_position_cap is None:
            return float("inf")
        sign = 1 if side == "bid" else -1
        now = now_ns(self._ex)
        self._update_taker_recovery(now)
        cap = self._taker_cap(inst)
        if self._taker_breaches_seen:
            if now < self._taker_pause_until:
                return 0
            pos = self._ex.get_positions().get(inst, 0)
            if abs(pos) > cap:
                if now < self._taker_ioc_until.get(inst, 0):
                    return 0
                outstanding = sum(o.volume for o in self._ex.get_outstanding_orders(inst).values() if o.side == side)
                return max(0, -sign * pos - outstanding)
            if cap < self.taker_position_cap:
                outstanding = sum(o.volume for o in self._ex.get_outstanding_orders(inst).values() if o.side == side)
                return max(0, cap - sign * pos - outstanding)
            return max(0, cap - sign * pos)
        pos = self._positions().get(inst, 0) * sign
        return max(0, cap - pos)

    def _index_option_delta(self, inst):
        """Black-Scholes delta of an OB5X option (0..1 calls, -1..0 puts): the option maker's latest mark, else the
        last valid one, else +-0.5."""
        row = self.option_mm.valuation.rows.get(inst) if self.option_mm else None
        d = row.get("delta") if row else None
        if d is not None:
            self._index_deltas[inst] = d
            return d
        return self._index_deltas.get(inst, 0.5 if inst.endswith("C") else -0.5)

    def _taker_room(self, inst, side, gdelta):
        """Lots a take may add: unlimited here (the position limit applies in _takes) unless inst is in a delta
        group: then only up to the band's upper bound (no band: 0), so it never triggers a band hedge."""
        b = self._grp_of.get(inst)
        if b is None:
            idx_w = self.fair.w.get(inst)
            if not idx_w:
                return float("inf")
            # The exchange's live limit-checker (per_underlying_hedged, logs9) counts an index constituent's delta as
            # position + weight/divisor * 0.0625 * OB5X_ETF position (TSLA, NVDA: exact to 1e-9 over 10 notifications);
            # index futures assumed 4x the ETF per lot (never held in logs9). Breach = instant forced cut at 2%.
            # + 0.25 per OB5X future and 0.25 x delta per OB5X option (live22 notices, see INDEX_UNIT)
            pos = self._positions()
            v = pos.get(inst, 0)
            for n, d in self.defs.items():
                t = _type(d)
                if t == "INDEX_TRACKING_ETF":
                    v += idx_w * 0.0625 * pos.get(n, 0)
                elif t == "INDEX_FUTURE":
                    v += idx_w * 0.25 * pos.get(n, 0)
                elif t == "INDEX_OPTION" and pos.get(n, 0) and getattr(d, "index_id", INDEX) == INDEX:
                    v += idx_w * 0.25 * self._index_option_delta(n) * pos.get(n, 0)
            sgn = 1 if side == "bid" else -1
            return max(0.0, self.risk_cap - sgn * v)
        band = self._band_of(b)
        if not band:
            return 0.0
        sgn = 1 if side == "bid" else -1
        return max(0.0, band[1] - sgn * gdelta(inst)) / self._w(inst, now_ns(self._ex))

    def _slow(self, now, ctx):
        """Off the reaction path (after this pass's actions): markouts, epochs, bandit, stats log."""
        if self._lat_csv is not None and self._lat_pending:
            try:
                self._flush_ioc_latency()
            except Exception as exc:      # live-only instrumentation must never stop trading
                self._lat_csv = None
                print(f"[fv_engine] ioc_latency.csv off: {exc!r}", file=sys.stderr, flush=True)
        for m in self._slow_mods:
            m.slow(now, ctx)
        if self.log_dir and now >= self._req_next:     # cumulative requests per module and instrument
            self._req_next = now + 10_000_000_000
            if self._req_csv is None:
                import csv
                import os
                path = os.path.join(self.log_dir, "requests.csv")
                new = not os.path.exists(path)
                self._req_csv = csv.writer(open(path, "a", newline="", buffering=1))
                if new:
                    self._req_csv.writerow(["time_ns", "module", "instrument", "requests", "edge", "cost"])
            other = self._sent.total - sum(self._req.values())
            for (mod, inst), n in sorted(self._req.items()):
                self._req_csv.writerow([now, mod, inst, n, None, None])
            self._req_csv.writerow([now, "other", "*", other, None, None])
            for k, v in self.stats.items():          # module edge / hedge cost, cumulative
                if "edge_lots" in v or "cost" in v:
                    self._req_csv.writerow([now, k, "edge", None, round(v.get("edge_lots", 0.0), 2),
                                            round(v.get("cost", 0.0), 2)])
        if self.log_dir and now >= self._asml_next and "ASML" in self.groups:
            self._asml_next = now + 60_000_000_000
            if self._asml_csv is None:
                import csv
                import os
                path = os.path.join(self.log_dir, "asml_positions.csv")
                new = not os.path.exists(path)
                self._asml_csv = csv.writer(open(path, "a", newline="", buffering=1))
                if new:
                    self._asml_csv.writerow(["time_ns", "time_utc", "instrument", "position", "group_delta"])
            pos, (st, fu) = self._positions(), self.groups["ASML"]
            gd = round(self._group_delta("ASML", now), 1)
            for i in st + fu:
                self._asml_csv.writerow([now, _utc_str(now), i, pos.get(i, 0), gd])
        pending = self._taker_pending
        if pending.resolution_ns and now >= getattr(self, "_next_resolution_log", 0):
            self._next_resolution_log = now + 60_000_000_000
            log = getattr(self._ex, "log_taker_recovery", None)
            if log is not None:
                def q(values, f):
                    values = sorted(values)
                    return values[min(len(values) - 1, int(f * len(values)))] / 1e6
                times, lag = pending.resolution_ns, pending.check_lag_ns
                log("taker_ioc_resolution", f"n {len(times)}; send->release ms p50 {q(times, .5):.1f} "
                                            f"p90 {q(times, .9):.1f} p99 {q(times, .99):.1f}; next room check after "
                                            f"release ms p50 {q(lag, .5):.1f} p90 {q(lag, .9):.1f}; snapshot "
                                            f"timeouts {pending.snapshot_misses}; late fills {pending.late_fills}; "
                                            f"expired {pending.expired}; fence {pending.fence_ns / 1e6:.0f} ms")
        if self.ctl is None or now < getattr(self, "_next_slow", 0):
            return
        self._next_slow = now + 100_000_000
        end = self.ctl.end
        self.ctl.slow(now, ctx)
        if self._off_csv is not None and now >= getattr(self, "_next_off", 0):   # index makers vs stock fair, 1/s
            self._next_off = now + 1_000_000_000
            for i in self.groups[INDEX][0]:
                mm, sf = self.fair.maker_mid(i), self.fair(i, ctx)
                if mm is not None and sf is not None:
                    ew = self.fair.off.get(i, (None,))[0]
                    self._off_csv.writerow([now, i, mm, round(sf, 4), round(mm - sf, 4),
                                            None if ew is None else round(ew, 4),
                                            round(self.fair.maker_inv[i]) if i in self.fair.maker_inv else None])
        if self._mod_csv is not None and end is not None and self.ctl.end != end:   # an epoch closed
            for k, v in self.stats.items():
                row = [now, k, int(v.get("fills", 0)), round(v.get("lots", 0), 2),
                       round(v.get("edge_lots", 0), 4), round(v.get("cost", 0), 4)]
                if "option_take" in self._option_strategies:
                    row.extend(int(v.get(key, 0)) for key in ("takes", "repriced_takes",
                                                             "stale_takes_skipped", "large_takes"))
                self._mod_csv.writerow(row)

    def _batch(self, exchange):
        """Live behind the guard: order actions go out together, one round trip per batch."""
        if hasattr(exchange, "batch"):
            return exchange.batch()
        return _SyncBatch(exchange, on_action=lambda: setattr(self, "_pc", None))

    def _exposure(self):
        if self._hedged_exposure is None:
            self._hedged_exposure = _HedgedExposure(self)
        return self._hedged_exposure

    def _send_hedges(self, exchange, ctx, now):
        batch, sent = self._batch(exchange), []
        mark = self._sent.total
        try:
            self._queue_hedges(exchange, ctx, now, batch, sent)
        finally:
            batch.flush()
            self._pc = None
            self._req[("hedges", "*")] += self._sent.total - mark
        for inst, p in sent:
            r = p.result()
            if r.success:
                self._hedge_ids[r.order_id] = inst
                self._inflight[inst] = (r.order_id, now)
        if sent:
            self._process_fills(exchange, [inst for inst, _ in sent])

    def _own_cross(self, exchange, inst, side, px):
        """Our orders on the other side of inst that an order at px would trade with (resting, or a quote
        whose order update has not arrived yet). The exchange rejects self-trades and may disconnect."""
        opp = "ask" if side == "bid" else "bid"
        out = {oid: o.price for oid, o in exchange.get_outstanding_orders(inst).items() if o.side == opp}
        oid = self._quotes.get((inst, opp))
        if oid is not None and oid not in out and oid in self._quote_px:
            out[oid] = self._quote_px[oid]
        return [oid for oid, p in out.items() if (px >= p - 1e-9 if side == "bid" else px <= p + 1e-9)]

    def _hedge_order(self, exchange, ctx, inst, lots):
        """(signed lots capped by the room to the limit, side, price) of a hedge IOC, or None."""
        side = "bid" if lots > 0 else "ask"
        # never send a hedge past the limit (it would disconnect, and be retried every tick)
        pos = self._positions().get(inst, 0)
        open_vol = sum(o.volume for o in exchange.get_outstanding_orders(inst).values() if o.side == side)
        lim = self._limit(inst)
        room = (lim - pos if side == "bid" else lim + pos) - open_vol
        lots = min(abs(lots), max(0, int(room))) * (1 if side == "bid" else -1)
        px = self._hedge_price(ctx, inst, side) if lots else None
        return None if px is None else (lots, side, px)

    def _reroute(self, exchange, ctx, inst, lots, now):
        """A hedge in inst would cross our own quote: move it to the group leg (other expiry, the stock,
        the ETF / an index future) with most room whose hedge does not. Returns (inst, order) or None."""
        b = self._grp_of.get(inst)
        if b is None:
            return None
        best = None
        for alt in self.groups[b][0] + self.groups[b][1]:
            if alt == inst:
                continue
            alt_lots = int(round(lots * self._w(inst, now) / self._w(alt, now)))
            h = self._hedge_order(exchange, ctx, alt, alt_lots) if alt_lots else None
            if h is None or self._own_cross(exchange, alt, h[1], h[2]):
                continue
            if best is None or abs(h[0]) * self._w(alt, now) > abs(best[1][0]) * self._w(best[0], now):
                best = (alt, h)
        if best is not None:
            alt, (alt_lots, _, _) = best
            self.owed[inst] -= alt_lots * self._w(alt, now) / self._w(inst, now)
            self.owed[alt] += alt_lots
            self.stats["hedge_reroute"]["lots"] += abs(alt_lots)
        return best

    def _queue_hedges(self, exchange, ctx, now, batch, sent):
        for inst, q in sorted(self.owed.items(), key=lambda kv: -abs(kv[1])):
            lots = int(round(q))
            if lots == 0:
                continue
            fl = self._inflight.get(inst)
            if fl and now - fl[1] < self.hedge_wait_ns:
                continue    # live: the fills of the last hedge may not have arrived yet
            if self._used(now) >= self.budget:
                return
            h = self._hedge_order(exchange, ctx, inst, lots)
            if h is None:
                continue
            cross = self._own_cross(exchange, inst, h[1], h[2])
            if cross:
                alt = self._reroute(exchange, ctx, inst, h[0], now)
                if alt is None:
                    # fallback: pull the quote(s) in the way and keep that side off briefly; hedge next pass
                    opp = "ask" if h[1] == "bid" else "bid"
                    for oid in cross:
                        if self._used(now) >= self.budget:
                            return
                        self._sent.append(now_ns(exchange))
                        batch.delete(inst, order_id=oid)
                        if self._quotes.get((inst, opp)) == oid:
                            del self._quotes[(inst, opp)]
                    self._hold[(inst, opp)] = now + 500_000_000
                    self.stats["hedge_cancel_quote"]["count"] += 1
                    continue
                inst, h = alt
                fl = self._inflight.get(inst)
                if fl and now - fl[1] < self.hedge_wait_ns:
                    continue    # owed moved; sent once the leg's last hedge has settled
            lots, side, px = h
            if inst == "OB5X_ETF" or _type(self.defs[inst]) == "STOCK":
                exposure = self._exposure()
                size = exposure.room(inst, side, abs(lots))
                if size == 0:
                    continue
                exposure.reserve(inst, side, size)
                lots = size if side == "bid" else -size
            self._sent.append(now_ns(exchange))
            sent.append((inst, batch.insert(inst, price=px, volume=abs(lots), side=side, order_type="ioc")))
            if self._hedge_csv is not None:
                self._hedge_csv.writerow([now, self._grp_of.get(inst, ""), inst, side, abs(lots), px])

    def _required_edge(self, module, inst, side):
        p = self._positions().get(inst, 0) * (1 if side == "bid" else -1)
        return max(0.0, module.min_edge * (1 + self.unwind * p / self.max_pos))

    def _exit_lots(self, module, inst, side):
        """Lots this trade may do at exit_edge: only what brings the position back towards 0."""
        if getattr(module, "exit_edge", None) is None:
            return 0
        return max(0, -self._positions().get(inst, 0) * (1 if side == "bid" else -1))

    def _take_priority(self, opportunity, exit_cap, ctx):
        """Expected value per request: compared with the best quote update's (_quote_value) for the last slots."""
        if not self.prioritize_actions:
            return opportunity.edge
        if opportunity.module == Bot625Taker.name and not opportunity.close_only:
            return self._taker_displayed_value(opportunity, ctx)   # executable lots x edge, one request
        size = min(opportunity.size, self._capacity(opportunity.instrument, opportunity.side))
        if exit_cap is not None:
            size = min(size, exit_cap)
        if opportunity.close_only:
            size = min(size, self._close_room(opportunity))
        plan = opportunity.plans[0] if opportunity.plans else ()
        if not opportunity.group:
            for hedge, ratio in plan:
                side = "ask" if (ratio > 0) == (opportunity.side == "bid") else "bid"
                size = min(size, self._capacity(hedge, side) / abs(ratio))
        return opportunity.edge * max(0, int(size)) / (1 + len(plan))

    def _close_room(self, opportunity, replacing=False):
        inst, side = opportunity.instrument, opportunity.side
        held = self._positions().get(inst, 0) * (1 if side == "ask" else -1)
        quote = self._quotes.get((inst, side)) if replacing else None
        working = sum(o.volume for oid, o in self._ex.get_outstanding_orders(inst).items()
                      if o.side == side and oid != quote)
        return max(0, held - working)

    def _pair_toward_zero(self, o, ctx):
        """The take moves its shared-limit pair value (MU + w UBER, PLTR + w SNDK) towards 0."""
        pair = self._shared_pair.get(o.instrument)
        if pair is None:
            return False
        primary, linked, beta = pair
        m_primary, m_linked = _taker_book_mid(ctx.books.get(primary)), _taker_book_mid(ctx.books.get(linked))
        if not m_primary or not m_linked:
            return False
        weight = beta * m_linked / m_primary
        pos = self._positions()
        value = pos.get(primary, 0) + weight * pos.get(linked, 0)
        coefficient = 1.0 if o.instrument == primary else weight
        return (1 if o.side == "bid" else -1) * coefficient * value < 0

    def _taker_displayed_value(self, o, ctx):
        inst, side = o.instrument, o.side
        size = min(o.size, int(self._capacity(inst, side)), self._taker_trial_room(inst, side))
        size = self._exposure().room(inst, side, size)
        book = ctx.books.get(inst)
        fair = getattr(o, "meta", {}).get("fair")
        if size <= 0 or book is None or fair is None:
            return 0.0
        sign = 1 if side == "bid" else -1
        value = 0.0
        for level in book.asks if sign == 1 else book.bids:
            if sign * (level.price - o.price) > 1e-9 or size <= 0:
                break
            lots = min(size, level.volume)
            value += lots * (sign * (fair - level.price) - 0.002)
            size -= lots
        return value

    def _takes(self, exchange, ctx, opps):
        mods = {m.name: m for m in self.modules}
        ranked = []
        for o in opps:
            m = mods[o.module]
            if o.close_only:
                ranked.append((o, None))
                continue
            if getattr(m, "util_exit", False):
                p = self._positions().get(o.instrument, 0) * (1 if o.side == "bid" else -1)
                if p < 0 and o.edge > m.min_edge * (1 - 2 * -p / self.max_pos):
                    ranked.append((o, -p))   # reducing: utilisation threshold, capped at the position
                elif p >= 0 and o.edge > self._required_edge(m, o.instrument, o.side):
                    ranked.append((o, None))
                continue
            if o.edge > self._required_edge(m, o.instrument, o.side):
                ranked.append((o, None))
            elif getattr(m, "exit_edge", None) is not None and o.edge > m.exit_edge \
                    and self._exit_lots(m, o.instrument, o.side) > 0:
                ranked.append((o, self._exit_lots(m, o.instrument, o.side)))   # exit only, capped at the position
        ranked.sort(key=lambda item: (not item[0].close_only, -self._take_priority(*item, ctx)))
        if self.taker_rank_value or self.select_tiers:
            iocs = (Bot625Taker.name, FutBotTaker.name) if self.select_tiers else (Bot625Taker.name,)
            fill = (lambda o: mods[o.module].fill_rate) if self.select_tiers else (lambda o: 1.0)
            slots = [i for i, (o, _) in enumerate(ranked) if o.module in iocs and not o.close_only]
            if len(slots) > 1:
                takes = sorted((ranked[i] for i in slots),
                               key=lambda item: (self.taker_pair_rank and not self._pair_toward_zero(item[0], ctx),
                                                 -self._taker_displayed_value(item[0], ctx) * fill(item[0])))
                for i, take in zip(slots, takes):
                    ranked[i] = take

        def skip(o, why):            # bot625_taker logs every detection it did not act on, with the reason
            if why == "budget" and o.module == Bot625Taker.name:
                self._taker_starved_until = now_ns(exchange) + TAKER_STARVED_NS
                self._taker_waiting = True
                if self._lat_csv is not None:
                    self._budget_first.setdefault((o.instrument, o.side, o.price), now_ns(exchange))
            cb = getattr(mods[o.module], "on_skip", None)
            if cb is not None:
                cb(o, why, now_ns(exchange))
        option_filled = False
        for k, (o, exit_cap) in enumerate(ranked):
            now = now_ns(exchange)
            module = mods[o.module]
            recheck_ns = getattr(module, "recheck_ns", None)
            if isinstance(module, StockReversion) or recheck_ns is not None and now - ctx.now >= recheck_ns:
                self.stats[o.module]["repriced_takes"] += 1
                refreshed = module.recheck(o, exchange, self.defs, now)
                if refreshed is None or (not refreshed.close_only and
                                         refreshed.edge <= self._required_edge(module, o.instrument, o.side)):
                    self.stats[o.module]["stale_takes_skipped"] += 1
                    continue
                o = refreshed
            legs = max((len(p) for p in o.plans), default=0)
            budget = self.budget
            if self.prioritize_actions and not o.close_only:
                budget -= int(budget > 1 and not legs)  # capacity for a hedge after a passive fill
                if (self._quote_opportunity_value > 0 and
                        self._take_priority(o, exit_cap, ctx) < self._quote_opportunity_value):
                    budget -= self.quote_action_reserve
            if self._used(now) + 1 + legs > budget:
                if self.prioritize_actions:
                    skip(o, "budget")
                    continue
                for o2, _ in ranked[k:]:
                    skip(o2, "budget")
                break
            if o.module == "option_take" and self._option_budget(now) < 1:
                skip(o, "option_budget")
                continue
            if (o.module in (Bot625Taker.name, FutBotTaker.name)
                    and self._own_cross(exchange, o.instrument, o.side, o.price)):
                skip(o, "self_trade")
                continue
            if o.module == Bot625Taker.name and self._stock_mm is not None:
                # the taker has priority on room: pull our stock_mm quote on that side if it is in the way
                qid = self._quotes.get((o.instrument, o.side))
                q = exchange.get_outstanding_orders(o.instrument).get(qid) if qid else None
                if (q is not None and self._take_plans.get(qid, ("",))[0] == StockMM.name
                        and self._capacity(o.instrument, o.side) < o.size and self._used(now) + 2 <= budget):
                    self._send(exchange, exchange.delete_order, o.instrument, order_id=qid)
                    self._req[(StockMM.name, o.instrument)] += 1
                    self._quotes.pop((o.instrument, o.side), None)
                    xid = self._smm_extra.pop((o.instrument, o.side), None)
                    if xid is not None and self._used(now) + 2 <= budget:
                        self._send(exchange, exchange.delete_order, o.instrument, order_id=xid)
                        self._req[(StockMM.name, o.instrument)] += 1
                    self._taker_risk_snapshot = None
                    self.stats[StockMM.name]["pulled_for_taker"] += 1
            size = min(o.size, int(self._capacity(o.instrument, o.side)))
            if self._fast is not None and o.module in (Bot625Taker.name, FutBotTaker.name):
                size -= self._fast.inflight_upto()[1].get((o.instrument, o.side), 0)   # fast IOCs not yet drained
            if o.module == Bot625Taker.name:
                size = min(size, self._taker_trial_room(o.instrument, o.side))
            if o.instrument == "OB5X_ETF" or _type(self.defs[o.instrument]) == "STOCK":
                size = self._exposure().room(o.instrument, o.side, size)
            if exit_cap is not None:
                size = min(size, exit_cap)
            if o.close_only:
                size = min(size, self._close_room(o))
            elif isinstance(module, StockReversion):
                working = sum(q.volume for q in exchange.get_outstanding_orders(o.instrument).values()
                              if q.side == o.side)
                size = min(size, module.size - working)
            if isinstance(module, StockReversion) and self._own_cross(exchange, o.instrument, o.side, o.price):
                continue  # the quote manager retires the crossing order before a later retry
            plan_ok = None
            if o.group:   # the hedge may be split over the legs: total room over all of them
                room = 0.0
                for (h, r), in o.plans:
                    hedge_side = "ask" if o.side == "bid" else "bid"
                    c = max(0.0, self._capacity(h, hedge_side))
                    if h not in self._stock_leg:   # fresh position + owed: earlier takes this tick count
                        p = self._positions().get(h, 0) + self.owed.get(h, 0.0)
                        c = min(c, max(0.0, (1 if o.side == "bid" else -1) * p))
                    room += c / r
                size = min(size, int(room + 1e-9))
                plan_ok = o.plans[0] if size >= 1 else None
            else:
                reserved = defaultdict(float)
                if isinstance(module, OptionTake):
                    for _, hedge, side, lots in self._option_quote_hedges():
                        reserved[hedge, side] += lots
                for plan in o.plans or [[]]:
                    s = size
                    for h, r in plan:
                        hedge_side = "ask" if (r > 0) == (o.side == "bid") else "bid"
                        room = (self._option_hedge_room(h, hedge_side) - reserved[h, hedge_side]
                                if isinstance(module, OptionTake) else self._capacity(h, hedge_side))
                        s = min(s, int(room / abs(r)))
                    if s >= 1:
                        plan_ok, size = plan, s
                        break
            if plan_ok is not None and size >= 1 and o.module == Bot625Taker.name:
                # A notice can arrive while sizing. Refresh immediately before reserving and sending.
                room = (self._taker_trial_room(o.instrument, o.side, refresh_risk=True)
                        if o.instrument in self._taker_risk_stocks else self._taker_trial_room(o.instrument, o.side))
                size = min(size, room)
            if size > 0 and self.final_options and (
                    o.instrument in self.option_mm.valuation.sources
                    or self._grp_of.get(o.instrument) in ("ASML", INDEX)):
                risk = self._final_risk(Ctx(exchange, self.defs, self.names, now_ns(exchange)))
                if o.instrument in risk.weights:
                    size = risk.room(o.instrument, o.side, size)
            if plan_ok is None or size < 1:
                skip(o, "limit")
                continue
            plans = [plan_ok] + [p for p in o.plans if p is not plan_ok] if o.plans else []
            if o.group:
                plans = o.plans
            if o.instrument == "OB5X_ETF" or _type(self.defs[o.instrument]) == "STOCK":
                self._exposure().reserve(o.instrument, o.side, size)
            sent_ns = now_ns(exchange)
            if self._timing is not None and o.module == Bot625Taker.name and not self._ioc_lapped:
                self._ioc_lapped = True
                self._timing["@pass_start_to_625_ioc"].append(time.perf_counter_ns() - self._pass_t0)
            t_send = time.time_ns() if self._lat_csv is not None and o.module == Bot625Taker.name else None
            r = self._send(exchange, exchange.insert_order, o.instrument, price=o.price, volume=size, side=o.side,
                           order_type="ioc")
            self._req[(o.module, o.instrument)] += 1
            if t_send is not None:
                try:
                    self._log_ioc_latency(o, ctx, size, t_send, r)
                except Exception as exc:      # live-only instrumentation must never stop trading
                    self._lat_csv = None
                    print(f"[fv_engine] ioc_latency.csv off: {exc!r}", file=sys.stderr, flush=True)
            if o.module == "option_take":
                self._option_sent.append(sent_ns)
            if o.module == Bot625Taker.name and o.instrument in self._taker_risk_stocks:
                self._taker_risk_snapshot = None
                if (not hasattr(exchange, "sim_time_ns")
                        and (r.success or str(getattr(r, "error_reason", "")).startswith("failed:"))):
                    # a reply (success) means the exchange has matched the IOC: release its remainder once its
                    # fills are applied; no reply (failed:) keeps the hedge_wait_ms deadline
                    self._taker_pending.reserve(o.instrument, o.side, size, getattr(r, "order_id", None),
                                                now_ns(exchange) + self.hedge_wait_ns,
                                                replied_ns=now_ns(exchange) if r.success else None, sent_ns=sent_ns)
            self.stats[o.module]["takes"] += 1
            self.stats[o.module]["edge_sum"] += o.edge
            if isinstance(module, OptionTake) and size > module.size:
                self.stats[o.module]["large_takes"] += 1
            if exit_cap is not None or o.close_only:
                self.stats[o.module]["exits"] += 1
            if o.module == Bot625Taker.name:
                self._taker_sent.append(now)
            if r.success:
                if o.module == Bot625Taker.name and self.taker_position_cap is not None:
                    self._taker_ioc_until[o.instrument] = now_ns(exchange) + self.hedge_wait_ns
                self._take_plans[r.order_id] = (o.module, plans, o.group)
                cb = getattr(mods[o.module], "on_sent", None)
                if cb is not None:
                    cb(r.order_id, o, size, now)
                previous_fills = self.stats[o.module]["fills"]
                self._process_fills(exchange, [o.instrument])
                if isinstance(module, OptionTake):
                    if self.stats[o.module]["fills"] > previous_fills:
                        # Account for the new hedge debt before sizing the next take. Net the
                        # option fills in this pass before spending a shared update on the hedge.
                        self._update_option_hedges(ctx)
                        option_filled = True
                elif any(self.owed.values()):
                    now = now_ns(exchange)
                    self._send_hedges(exchange, Ctx(exchange, self.defs, self.names, now), now)
            else:
                skip(o, f"refused: {getattr(r, 'error_reason', '')}"[:80])
        if option_filled and any(self.owed.values()):
            now = now_ns(exchange)
            fresh = Ctx(exchange, self.defs, self.names, now)
            self._update_option_hedges(fresh)
            self._send_hedges(exchange, fresh, now)

    def _log_ioc_latency(self, o, ctx, size, t_send, r):
        """ioc_latency.csv (live): the 625 book's exchange time and local receive, the pass start, the detection,
        the send call and its reply (wall ns), and how long the detection waited for budget."""
        t_reply = time.time_ns()
        stamp = getattr(ctx.books.get(o.instrument), "timestamp", None)
        exch_us = (stamp - _EPOCH) // _US if stamp is not None else None
        recv = self._ex.feed_recv_ns(exch_us) if hasattr(self._ex, "feed_recv_ns") else None
        trig_exch, trig_recv = self._ex.loop_trigger() if hasattr(self._ex, "loop_trigger") else (None, None)
        first = self._budget_first.pop((o.instrument, o.side, o.price), None)
        if len(self._budget_first) > 2000:
            self._budget_first.clear()
        row = [t_send, o.instrument, o.side, size, None if exch_us is None else exch_us * 1000,
               recv, trig_exch, trig_recv, self._pass_wall, self._detect_wall, t_reply,
               None if first is None else t_send - first, self._lat_path, int(bool(r.success))]
        m = getattr(o, "meta", {})
        key = (o.instrument, "ask" if o.side == "bid" else "bid", round(o.price, 6))
        self._lat_pending.append((t_reply + 300_000_000, row, key, m.get("trigger")))

    def _flush_ioc_latency(self, force=False):
        """Rows wait 300 ms so the order event and the book detection of the same 625 order are both known."""
        if not self._lat_pending:
            return
        taker = self._mods[Bot625Taker.name]
        wall = time.time_ns()
        while self._lat_pending and (force or wall >= self._lat_pending[0][0]):
            _, row, key, trigger = self._lat_pending.popleft()
            order = taker.recent_new.get(key, (None, None))
            self._lat_csv.writerow(row + [trigger, order[0], order[1], taker.book_first.get(key)])

    def _observe_quote_flow(self, exchange, quotes, now):
        poll = getattr(exchange, "poll_new_trade_ticks", None)
        if poll is None:
            return
        instruments = {o.instrument for o in quotes}
        if self.option_mm and self.option_mm.max_quote_sides is not None:
            instruments.update(self.option_mm.valuation.sources)
        for inst in instruments:
            flow = self._recent_quote_flow[inst]
            for tr in poll(inst):
                if tr.timestamp is not None:
                    stamp = _timestamp_ns(tr.timestamp)
                    if now - 5_000_000_000 <= stamp <= now:
                        flow.append((stamp, tr.aggressor_side, tr.price, tr.volume))
            while flow and flow[0][0] < now - 5_000_000_000:
                flow.popleft()

    def _quote_value(self, ctx, o, for_update=False):
        inst, side = o.instrument, o.side
        sign = 1 if side == "bid" else -1
        oid = self._quotes.get((inst, side))
        cur = ctx.orders.get(inst, {}).get(oid)
        same_price = cur is not None and abs(cur.price - o.price) < 1e-9
        size = min(o.size, int(self._capacity(inst, side, replacing_quote=True)))
        if o.close_only:
            size = min(size, self._close_room(o, replacing=True))
        if o.band:
            size = min(size, int(self._band_room(inst, side, ctx.now)))
        for hedge, ratio in (o.plans[0] if o.plans else []):
            hedge_side = "ask" if (ratio > 0) == (side == "bid") else "bid"
            room = (self._option_hedge_room(hedge, hedge_side) if o.module == "option_mm"
                    else self._capacity(hedge, hedge_side))
            size = min(size, int(room / abs(ratio)))
        if size < 1 or (for_update and same_price and size >= cur.volume >= max(1, size // 2)):
            return 0.0
        if hasattr(o, "option_score"):
            return o.option_score * size / self.option_mm.size
        book = ctx.books.get(inst)
        levels = (book.bids if side == "bid" else book.asks) if book else ()
        # A new order queues behind displayed volume at its own price; an existing order keeps its place.
        ahead = sum(level.volume for level in levels if sign * (level.price - o.price) > 1e-9
                    or not same_price and abs(level.price - o.price) <= 1e-9)
        flow = sum(volume for stamp, aggressor, price, volume in self._recent_quote_flow[inst]
                   if ctx.now - stamp <= 5_000_000_000 and aggressor == ("ask" if side == "bid" else "bid")
                   and sign * (o.price - price) >= -1e-9)
        expected = min(size, max(0.5, flow / 5) * size / (size + ahead))
        value = max(0.0, o.edge) * expected / (2 if cur and not same_price else 1)
        return value * 1.15 if same_price and not for_update else value

    def _select_quotes(self, ctx, quotes):
        if self.option_mm is None or self.option_mm.max_quote_sides is None:
            return quotes
        options = [o for o in quotes if o.module == "option_mm" and self._quote_value(ctx, o) > 0]
        options.sort(key=lambda o: -self._quote_value(ctx, o))
        return [o for o in quotes if o.module != "option_mm"] + options[:self.option_mm.max_quote_sides]

    def _maintain_quotes(self, exchange, ctx, opps):
        batch, inserts = self._batch(exchange), []
        self._batch_new, self._batch_sizes = {}, {}
        try:
            self._queue_quotes(exchange, ctx, opps, batch, inserts)
        finally:
            batch.flush()
            self._batch_new = {}
            self._pc = None
        for key, o, p in inserts:
            r = p.result()
            if r.success and o.module == StockMM.name:
                self._stock_mm.born[r.order_id] = now_ns(exchange)
            if r.success and len(key) == 3:        # stock_mm second order (queue mode)
                self._smm_extra[key[:2]] = r.order_id
                self._quote_px[r.order_id] = o.price
                self._take_plans[r.order_id] = (o.module, o.plans, o.group)
            elif r.success:
                self._quotes[key] = r.order_id
                self._quote_px[r.order_id] = o.price
                self._quote_left[r.order_id] = self._batch_sizes.get(key, 0)
                self._take_plans[r.order_id] = (o.module, o.plans, o.group)
                if self.final_options and o.module == OptionMM.name:
                    self.option_mm.quote_live(r.order_id, o)

    def _quote_rank(self, inst):
        if inst in self._stock_mm_insts:     # request priority: taker > stock_mm > the other quotes
            return -1
        t = _type(self.defs[inst])
        if t == "INDEX_TRACKING_ETF":
            return 0
        if t == "STOCK_FUTURE":
            return 1
        if inst.endswith("_DUAL"):
            base = inst[:-5]
            return 2 if any(_type(d) == "STOCK_FUTURE" and d.base_instrument_id == base
                            for d in self.defs.values()) else 3
        return 4

    def _fut_mm_cap(self, exchange, inst, side):
        """Largest fut_mm quote on an ASML future that keeps |position| <= fut_mm_pos_cap and |sum over the
        ASML futures, incl. fut_mm's other resting quotes on this side| <= fut_mm_sum_cap; None: not capped."""
        futs = [f for f in self.groups.get("ASML", ((), ()))[1] if not f.endswith("_DUAL")]
        if inst not in futs:
            return None
        pos, sgn = self._positions(), 1 if side == "bid" else -1
        cap = 10 ** 9
        if self.fut_mm_pos_cap:
            cap = self.fut_mm_pos_cap - sgn * pos.get(inst, 0)
        if self.fut_mm_sum_cap:
            resting = sum(o.volume for f in futs if f != inst
                          for o in exchange.get_outstanding_orders(f).values() if o.side == side)
            cap = min(cap, self.fut_mm_sum_cap - sgn * sum(pos.get(f, 0) for f in futs) - resting)
        if cap < 50:
            self.stats["fut_mm_cap"][f"{inst} {side} capped"] += 1
        return int(max(0, cap))

    def _queue_quotes(self, exchange, ctx, opps, batch, inserts):
        """Decide every quote action and queue it on the batch (deletes before the inserts that
        replace them). A replacing insert is sized as if the old quote could still fill completely:
        live, the delete and insert are in flight together."""
        exposure = self._exposure()
        want = {}
        for o in sorted(opps, key=lambda o: -o.edge):
            want.setdefault((o.instrument, o.side), o)
        # orphans: a resting order we no longer track (its delete was refused, e.g. by the guard's rate
        # limit, after the replacement went out) would sit at a stale price; delete it
        tracked = set(self._quotes.values()) | set(self._smm_extra.values())
        if self.prepos is not None:            # preposition orders are not quotes: never orphans
            tracked |= {r["oid"] for r in self.prepos.cur.values()}
        for inst in {k[0] for k in want} | {k[0] for k in self._quotes}:
            for oid in list(exchange.get_outstanding_orders(inst)):
                if oid not in tracked and self._used(now_ns(exchange)) < self.budget:
                    self._sent.append(now_ns(exchange))
                    batch.delete(inst, order_id=oid)
                    self.stats["orphans"]["deleted"] += 1
        for key in list(self._quotes):
            if key not in want:
                want[key] = None
        now = now_ns(exchange)
        for key, until in list(self._hold.items()):   # pulled for a hedge in the other direction
            if now >= until:
                del self._hold[key]
            elif key in want:
                want[key] = None
        if self.drop_duals:            # budget short: the taker's IOCs come first; cancel quotes we cannot keep fresh
            while self._taker_sent and self._taker_sent[0] <= now - 5_000_000_000:
                self._taker_sent.popleft()
            rate = len(self._taker_sent) / 5.0
            for key in want:
                lim = self.drop_duals.get(key[0])
                if lim is not None and rate >= lim:
                    want[key] = None
                    self.stats["dropped_" + key[0]]["ticks"] += 1
        # Reserve same-direction hedge capacity for option quotes across strikes.
        # A pending delete may still fill, so release its reservation on a later pass.
        reserved = defaultdict(float)
        previous = {}
        option_working = set()
        if self.option_mm:
            for key, hedge, direction, lots in self._option_quote_hedges():
                reserved[hedge, direction] += lots
                previous[key, hedge, direction] = lots
            for key, oid in self._quotes.items():
                module, _, _ = self._take_plans[oid]
                order = ctx.orders.get(key[0], {}).get(oid)
                if module == "option_mm" and order:
                    option_working.add(key)
        # the budget goes first to removing quotes, then by fills per action (live 4 Dec):
        # ETF > futures on a stock > X_DUAL with futures (ASML_DUAL) > other X_DUAL > index futures
        if self.select_tiers:
            half = 0.5 ** ((now - self._qv_t) / 60e9) if self._qv_t is not None else 1.0
            self._qv_t = now
            for d in (self._qv_edge, self._qv_req):
                for k in d:
                    d[k] *= half
        qv = (lambda i: -(self._qv_edge[i] + 0.4 * 20) / (self._qv_req[i] + 20)) if self.select_tiers else (lambda i: 0)
        bulk, bulk_done = set(), set()
        if self.requote_delete_all:
            for inst in {k[0] for k, o in want.items() if o is not None}:
                ob, oa = want.get((inst, "bid")), want.get((inst, "ask"))
                ib, ia = self._quotes.get((inst, "bid")), self._quotes.get((inst, "ask"))
                if (ob is None or oa is None or ib is None or ia is None or inst in self._option_insts
                        or ob.close_only or oa.close_only or ob.module == "option_mm" or oa.module == "option_mm"):
                    continue
                live = exchange.get_outstanding_orders(inst)
                if set(live) != {ib, ia}:
                    continue
                if abs(live[ib].price - ob.price) > 1e-9 and abs(live[ia].price - oa.price) > 1e-9:
                    bulk.add(inst)
        order = sorted(want.items(), key=lambda kv: (
            kv[1] is not None,
            -(self._quote_value(ctx, kv[1], for_update=True) if self.prioritize_actions and kv[1] else 0),
            qv(kv[0][0]),
            self._quote_rank(kv[0][0]),
            -getattr(kv[1], "option_score", 0.0),
        ))
        risk = self._final_risk(ctx) if self.final_options else None
        option_mark = option_iid = None
        qv_mark = qv_inst = None
        smm_mark = None
        req_mark = req_key = None
        try:
            for (inst, side), o in order:
                if qv_mark is not None:
                    self._qv_req[qv_inst] += self._sent.total - qv_mark
                qv_mark, qv_inst = self._sent.total, inst
                if smm_mark is not None:            # stock_mm requests, for its own rate cap
                    self._stock_mm_sent.extend([now_ns(exchange)] * (self._sent.total - smm_mark))
                    smm_mark = None
                if req_mark is not None:
                    self._req[req_key] += self._sent.total - req_mark
                req_mark = self._sent.total
                qmod = o.module if o is not None else self._take_plans.get(self._quotes.get((inst, side)), ("quotes",))[0]
                req_key = (qmod, inst)
                if inst in self._stock_mm_insts:
                    t_now = now_ns(exchange)
                    while self._stock_mm_sent and self._stock_mm_sent[0] <= t_now - 1_000_000_000:
                        self._stock_mm_sent.popleft()
                    if o is not None and len(self._stock_mm_sent) >= self._stock_mm.max_req_per_s:
                        self.stats[StockMM.name]["rate_capped"] += 1
                        continue                     # keep what rests; withdrawing (o None) is always allowed
                    if o is not None and self._defer_for_taker(t_now, 2):
                        continue
                    smm_mark = self._sent.total
                if option_mark is not None:
                    if self.option_budget_per_s is not None:
                        self._count_option_requests(option_mark)
                    if self.final_options:
                        self.option_mm.count_requests(option_iid, self._sent.total - option_mark)
                    option_mark = None
                now = now_ns(exchange)
                if o is not None and o.module == "option_mm" and not self.option_mm.sweep_allows(inst, now):
                    o = None
                if self._used(now) >= self.budget:
                    return
                oid = self._quotes.get((inst, side))
                cur = exchange.get_outstanding_orders(inst).get(oid) if oid else None
                if oid and cur is None:
                    del self._quotes[(inst, side)]
                    oid = None
                if (inst, side) in self._smm_extra:     # stock_mm queue mode: the second order at our price
                    xid = self._smm_extra[(inst, side)]
                    xo = exchange.get_outstanding_orders(inst).get(xid)
                    if xo is None:
                        del self._smm_extra[(inst, side)]
                    elif cur is None and o is not None and abs(xo.price - o.price) < 1e-9:
                        self._quotes[(inst, side)] = oid = xid      # the first one filled: the second takes over
                        cur = xo
                        del self._smm_extra[(inst, side)]
                    elif cur is None or o is None or abs(xo.price - cur.price) > 1e-9 or abs(o.price - xo.price) > 1e-9:
                        self._sent.append(now)
                        batch.delete(inst, order_id=xid)
                        del self._smm_extra[(inst, side)]
                guarded = risk is not None and inst in risk.weights
                if guarded and cur and risk.room(inst, side, cur.volume, existing=cur.volume) < cur.volume:
                    o = None
                if inst in self._option_insts and (self.final_options or self.option_budget_per_s is not None):
                    option_mark, option_iid = self._sent.total, inst
                if inst in self._option_insts and self.option_budget_per_s is not None:
                    # options get the idle budget only; withdrawing a quote (o None) or one now through fair is
                    # always allowed
                    if o is not None and self._option_budget(now) < (2 if cur else 1):
                        old_edge = o.edge + (cur.price - o.price) * (1 if side == "ask" else -1) if cur else 0
                        floor = self.option_mm.FINAL_FLOORS[self.option_mm.arms[inst]] if hasattr(o, "option_score") else 0
                        if not cur or (old_edge >= floor - 1e-9
                                       and (not hasattr(o, "option_score") or cur.volume <= o.size)):
                            continue
                        o = None
                size = hard = risk_size = 0
                if o is not None:
                    hard = int(self._capacity(inst, side, replacing_quote=True))
                    if o.close_only:
                        hard = min(hard, self._close_room(o, replacing=True))
                    risk_size = hard
                    size = min(o.size, hard)
                    if o.module == StockMM.name:   # the taker's room: per_underlying / band, pair limits, its 90 cap
                        held = cur.volume if cur else 0
                        gd = lambda i: self._group_delta(self._grp_of[i], now) if i in self._grp_of else 0.0
                        extra = min(self._taker_room(inst, side, gd), self._taker_trial_room(inst, side, refresh_risk=True)
                                    + (held if inst in self._taker_risk_stocks else 0))
                        if inst in self._shared_pair or self.fair.w.get(inst):
                            extra -= self.stock_mm_taker_room   # paired / index stocks: keep room for the taker
                        risk_size = min(risk_size, int(max(0, extra)))
                        size = min(size, risk_size)
                    if o.module == "fut_mm" and (self.fut_mm_pos_cap or self.fut_mm_sum_cap):
                        cap = self._fut_mm_cap(exchange, inst, side)
                        if cap is not None:
                            risk_size = min(risk_size, cap)
                            size = min(size, risk_size)
                    if guarded:
                        if hasattr(o, "option_score"):
                            maker = self.option_mm
                            maker.cap_checks += 1
                            group, _, _ = risk.weights[inst]
                            pos = risk.positions.get(inst, 0)
                            bid, ask = risk.working[inst, "bid"], risk.working[inst, "ask"]
                            sign = 1 if side == "bid" else -1
                            other = risk.gross[group] - max(abs(pos + bid), abs(pos - ask))
                            held = cur.volume if cur else 0
                            if other + sign * pos + risk.working[inst, side] - held + size > maker.cap:
                                maker.cap_bound += 1
                            if risk.room(inst, side, size, existing=held) < size:
                                maker.risk_bound += 1
                        risk_size = min(risk_size, risk.room(inst, side, hard, existing=cur.volume if cur else 0))
                        size = min(size, risk_size)
                    if o.band:
                        risk_size = min(risk_size, int(self._band_room(inst, side, now)))
                        size = min(size, risk_size)
                    for h, r in (o.plans[0] if o.plans else []):
                        hedge_side = "ask" if (r > 0) == (side == "bid") else "bid"
                        if o.module == "option_mm":
                            old = previous.get(((inst, side), h, hedge_side), 0)
                            room = self._option_hedge_room(h, hedge_side) - reserved[h, hedge_side] + old
                        else:
                            room = self._capacity(h, hedge_side)
                        risk_size = min(risk_size, int(room / abs(r)))
                        size = min(size, risk_size)
                        if o.module == "option_mm":
                            reserved[h, hedge_side] += max(0, size * abs(r) - old)
                if size < 1:
                    if cur:
                        self._sent.append(now)
                        batch.delete(inst, order_id=oid)
                        module = self._take_plans.get(oid, (None,))[0]
                        if module not in ("option_mm", "stock_reversion"):
                            self._quotes.pop((inst, side), None)
                    continue
                can_add = (not self.prioritize_actions or o.close_only or self.budget <= 1
                           or self._used(now) < self.budget - 1)
                if cur and abs(cur.price - o.price) < 1e-9:
                    # The old order can fill before its amend takes effect.
                    if exposure.over_limit(inst, side):
                        self._sent.append(now)
                        batch.delete(inst, order_id=oid)
                        self._quotes.pop((inst, side), None)
                        continue
                    if size != cur.volume:
                        if cur.volume <= risk_size and not self._routine_quote_room(now):
                            continue
                        if (o.module == StockMM.name and self._stock_mm.strict and not self._stock_mm.queue and size > cur.volume
                                and (inst, side) not in self._stock_mm.filled):
                            continue        # stock_mm grows a resting quote only after a fill (shrinking: forced)
                        if o.module == StockMM.name:
                            self._stock_mm.filled.discard((inst, side))
                        if o.module == StockMM.name and self._stock_mm.queue and size > cur.volume:
                            # restore size with a second order at the same price: the first keeps its queue place
                            if (inst, side) in self._smm_extra or not can_add:
                                continue
                            add = size - cur.volume
                            if guarded:
                                add = risk.room(inst, side, add)
                            add = exposure.room(inst, side, add)
                            if add < 1:
                                continue
                            exposure.reserve(inst, side, add)
                            if guarded:
                                risk.reserve(inst, side, add)
                            self._sent.append(now)
                            self._batch_sizes[(inst, side, 2)] = add
                            self._stock_mm.extras[inst] += 1
                            inserts.append(((inst, side, 2), o, batch.insert(inst, price=o.price, volume=add, side=side,
                                                                             order_type="limit")))
                            continue
                        if size > cur.volume:   # an in-flight fill + the new volume must fit: assume it all fills
                            if not can_add or (self.prioritize_actions and cur.volume >= max(1, size // 2)):
                                continue
                            size = max(cur.volume, size - cur.volume)
                        elif cur.volume - 1 + size > hard and not (o.module == StockMM.name and self._stock_mm.queue):
                            # an amend sets the remaining volume: after an in-flight fill of up to
                            # cur.volume - 1 lots, a smaller amend can still add exposure past the limit
                            self._sent.append(now)
                            batch.delete(inst, order_id=oid)
                            if o.module != "option_mm" and not o.close_only:
                                self._quotes.pop((inst, side), None)
                            continue
                        extra = max(0, size - cur.volume)
                        if (size != cur.volume and exposure.room(inst, side, size) == size
                                and (not guarded or not extra or risk.room(inst, side, extra) == extra)):
                            if guarded and extra:
                                risk.reserve(inst, side, extra)
                            self._sent.append(now)
                            exposure.reserve(inst, side, size)
                            batch.amend(inst, order_id=oid, volume=size)
                            if oid in self._quote_left:   # amend sets the remaining volume
                                self._quote_left[oid] = size
                        elif self.taker_request_reserve and cur.volume > risk_size:
                            self._sent.append(now)
                            batch.delete(inst, order_id=oid)
                    continue
                if self.taker_request_reserve and cur and (cur.volume > risk_size or exposure.over_limit(inst, side)):
                    self._sent.append(now)
                    batch.delete(inst, order_id=oid)
                    continue
                if not can_add or not self._routine_quote_room(now, actions=2 if cur and inst not in bulk_done else 1):
                    if self.taker_request_reserve and cur and not o.close_only:
                        old_edge = o.edge + (cur.price - o.price) * (1 if side == "ask" else -1)
                        if old_edge < -1e-9:
                            self._sent.append(now)
                            batch.delete(inst, order_id=oid)
                    continue
                if o.module == "option_mm" and self.option_mm.max_quote_sides is not None:
                    if (inst, side) not in option_working and len(option_working) >= self.option_mm.max_quote_sides:
                        continue
                if o.module == "stock_reversion" and self._own_cross(exchange, inst, side, o.price):
                    continue
                if cur:
                    if o.module == "option_mm" or o.close_only:
                        # Confirm disappearance on the next pass before replacing. A
                        # refused delete leaves the old order tracked and retryable.
                        self._sent.append(now)
                        batch.delete(inst, order_id=oid)
                        continue
                    size = min(size, int(self._capacity(inst, side)))   # counts the old quote as if it fills
                    if inst in bulk:
                        if inst not in bulk_done:     # one delete_orders removes both our quotes
                            bulk_done.add(inst)
                            self._sent.append(now)
                            batch.delete_orders(inst)
                            self.stats["requote"]["delete_orders"] += 1
                    else:
                        self._sent.append(now)
                        batch.delete(inst, order_id=oid)
                    self._quotes.pop((inst, side), None)
                    if size < 1 or self._used(now) >= self.budget - int(self.prioritize_actions and self.budget > 1):
                        continue
                if guarded:
                    size = risk.room(inst, side, size)
                size = exposure.room(inst, side, size)
                if size < 1:
                    continue
                exposure.reserve(inst, side, size)
                if guarded:
                    risk.reserve(inst, side, size)
                self._sent.append(now)
                self._batch_new[(inst, side)] = size
                self._batch_sizes[(inst, side)] = size
                if o.module == "option_mm":
                    option_working.add((inst, side))
                inserts.append(((inst, side), o, batch.insert(inst, price=o.price, volume=size, side=side,
                                                              order_type="limit")))
        finally:
            if qv_mark is not None:
                self._qv_req[qv_inst] += self._sent.total - qv_mark
            if req_mark is not None:
                self._req[req_key] += self._sent.total - req_mark
            if smm_mark is not None:
                self._stock_mm_sent.extend([now_ns(exchange)] * (self._sent.total - smm_mark))
            if option_mark is not None:
                if self.option_budget_per_s is not None:
                    self._count_option_requests(option_mark)
                if self.final_options:
                    self.option_mm.count_requests(option_iid, self._sent.total - option_mark)
