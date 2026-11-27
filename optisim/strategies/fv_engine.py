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
import time
from collections import deque, defaultdict
from dataclasses import dataclass, field
from datetime import timezone

R = 0.03
INDEX = "OB5X"


def now_ns(exchange):
    return exchange.sim_time_ns() if hasattr(exchange, "sim_time_ns") else time.time_ns()


def _type(inst):
    t = inst.instrument_type
    return getattr(t, "name", t)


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
BOT_SIZES = {"ASML": (500, 625, 200)}   # limit-order bot sizes per stock (comp exchange, 27 Nov)


class FairValue:
    """fair(X) = median of the latest bid/ask pair mids of X's limit-order bots, recognised by size in the
    public per-order feed (exchange._i.poll_new_orders, live and in the sim); the book mid otherwise.
    X_DUAL -> fair(X); futures on X -> fair(X) * exp(r * tau).
    Comp 27 Nov: predicts the fair 5 s ahead better than the bots' BBO mid (mean error 0.061 vs 0.071)."""

    def __init__(self, sizes=None):
        self.sizes = BOT_SIZES if sizes is None else sizes
        self.last = {}      # (X, size, side) -> latest price

    def update(self, exchange):
        feed = getattr(exchange, "_i", None)
        if feed is None or not hasattr(feed, "poll_new_orders"):
            return
        for x, sizes in self.sizes.items():
            for o in feed.poll_new_orders(x):
                if o.action == "new" and o.order_type == "limit" and o.volume in sizes:
                    self.last[(x, o.volume, o.side)] = o.price

    def stock(self, x, ctx):
        mids = [(self.last[(x, v, "bid")] + self.last[(x, v, "ask")]) / 2 for v in self.sizes.get(x, ())
                if (x, v, "bid") in self.last and (x, v, "ask") in self.last]
        return statistics.median(mids) if mids else ctx.mid(x)

    def __call__(self, iid, ctx):
        d = ctx.defs[iid]
        t = _type(d)
        if t == "STOCK_FUTURE":
            s = self.stock(d.base_instrument_id, ctx)
            return None if s is None else s * math.exp(R * ctx.tau(iid))
        if iid.endswith("_DUAL"):
            return self.stock(iid[:-5], ctx)
        return self.stock(iid, ctx)


class FutMM(Module):
    """Passive quotes in each future on X and in X_DUAL, around fair = FairValue.
    ask = max(fair + min_edge, best other ask - tick), bid symmetric, size 50. A quote is kept until fair
    moves more than `requote` from where it was set or it is no longer the best price; then it is reset.
    Fills are not hedged one by one: they go into the X group delta, which the engine's band hedges.
    Target: the uninformed 50-lot IOC taker (~54/min per expiry, ~58/min in X_DUAL; ~38% would trade at
    fair+0.2, ~32% at fair+0.5, zero markout)."""
    name = "fut_mm"

    def __init__(self, base="ASML", min_edge=0.10, size=50, requote=0.03):
        self.base, self.min_edge, self.size, self.requote = base, min_edge, size, requote
        self._set_fair = {}            # (inst, side) -> fair when the quote was set
        self.best_ticks = defaultdict(int)
        self.ticks = 0

    def setup(self, defs):
        futs = sorted(n for n in defs if _type(defs[n]) == "STOCK_FUTURE" and defs[n].base_instrument_id == self.base)
        self.insts = futs + ([self.base + "_DUAL"] if self.base + "_DUAL" in defs else [])
        self.inputs = self.insts + [self.base]

    def opportunities(self, ctx):
        out = []
        self.ticks += 1
        for inst in self.insts:
            fair = ctx.fv(inst)
            if fair is None:
                continue
            t = ctx.tick(inst)
            mine = {o.side: o for o in ctx.orders.get(inst, {}).values()}
            for side, sgn in (("bid", -1), ("ask", 1)):
                other = ctx.best(inst, side, exclude_own=True)
                cur = mine.get(side)
                if cur is not None:
                    top = ctx.best(inst, side)
                    if top and abs(top[0] - cur.price) < 1e-9:
                        self.best_ticks[(inst, side)] += 1
                keep = False
                f0 = self._set_fair.get((inst, side))
                if cur is not None and f0 is not None and abs(fair - f0) <= self.requote:
                    still_best = other is None or (cur.price <= other[0] + 1e-9 if side == "ask"
                                                   else cur.price >= other[0] - 1e-9)
                    keep = still_best
                if keep:
                    px = cur.price
                else:
                    if side == "ask":
                        px = fair + self.min_edge if other is None else max(fair + self.min_edge, other[0] - t)
                        px = round_to_tick(px, t, True)
                    else:
                        px = fair - self.min_edge if other is None else min(fair - self.min_edge, other[0] + t)
                        px = round_to_tick(px, t, False)
                    self._set_fair[(inst, side)] = fair
                out.append(Opp(self.name, inst, side, px, self.size, sgn * (px - fair), [], "quote", band=True))
        return out


MODULES = {m.name: m for m in (DualArb, DualMM, StockFutures, EtfFutures, IndexBasket, PutCallParity, SmallMM,
                               FutMM)}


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
}
DEFAULT_ON = ("dual_arb", "stock_futures", "etf_futures", "index_basket", "pcp")
GROUP_MODULES = ("dual_arb", "dual_mm", "stock_futures", "fut_mm")   # their hedges live in the X/X_DUAL/X futures group


class FVEngine:
    def __init__(self, modules=None, position_limit=30, max_actions_per_s=20, hedge_slack=0.05, unwind=1.0,
                 hedge_wait_ms=200, delta_limit=95, band=None, fair_sizes=None):
        """modules: None (DEFAULT_MODULES), a comma-separated string of module names (with default
        params, e.g. "dual_arb,stock_futures" from the live runner's --param modules=...), a list of
        Module instances, or {module name: kwargs}.
        band: (lo, hi) group-delta band, e.g. (20, 50): the X group delta (X, X_DUAL, futures * exp(r tau))
        is left alone while |delta| <= hi; beyond it, it is hedged back to lo, spread over X / X_DUAL by
        their room. Without a band every residual >= 1 lot is hedged (per-fill hedges + reconciliation).
        fair_sizes: {stock: bot sizes} for FairValue (default BOT_SIZES)."""
        self.band = tuple(band) if band else None
        self.fair = FairValue(fair_sizes)
        self._ctx = None
        self._pc = None
        if modules is None:
            modules = {k: DEFAULT_MODULES[k] for k in DEFAULT_ON}
        if isinstance(modules, str):
            modules = {k: DEFAULT_MODULES.get(k, {}) for k in modules.split(",") if k}
        if isinstance(modules, dict):
            modules = [MODULES[k](**(v or {})) for k, v in modules.items()]
        self.modules = modules
        self.max_pos = position_limit
        self.budget = max_actions_per_s
        self.slack = hedge_slack
        self.unwind = unwind
        self.hedge_wait_ns = int(hedge_wait_ms * 1e6)
        self.delta_limit = delta_limit     # cap on stocks alone in their delta group (TSLA, NVDA, AAPL):
                                           # |delta| >= 100 for 10 s is a penalty and nothing offsets them
        self._sent = deque()
        self.owed = defaultdict(float)       # instrument -> lots still to trade for hedges (signed)
        self._take_plans = {}                # order id -> (module, plans) for orders whose fills need hedging
        self._hedge_ids = {}                 # hedge order id -> instrument
        self._inflight = {}                  # instrument -> (order id, sent ns) of the last hedge IOC
        self._quotes = {}                    # (instrument, side) -> order id
        self._foreign = defaultdict(float)   # group-leg lots owed for other modules' hedges (index, pcp)
        self._resid_since = {}               # group -> (first ns a residual delta was seen)
        self.defs = None
        self.stats = defaultdict(lambda: defaultdict(float))   # module -> counters

    # ---- bookkeeping ----
    def _setup(self, exchange):
        self.defs = exchange.get_instruments()
        for m in self.modules:
            m.setup(self.defs)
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
        self._stock_leg = {h: b for b, (st, _) in self.groups.items() for h in st}
        self._grp_of = {i: b for b, (st, fu) in self.groups.items() for i in st + fu}
        self._solo = {n for n in self.names if _type(self.defs[n]) == "STOCK" and not n.endswith("_DUAL")
                      and n not in self._stock_leg and n + "_DUAL" not in self.defs}

    def _limit(self, inst):
        return min(self.max_pos, self.delta_limit) if inst in self._solo else self.max_pos

    def _group_delta(self, b, now):
        """Net delta of our own group trades: positions + owed hedges, minus other modules' hedges."""
        stocks, futs = self.groups[b]
        pos = self._positions()
        d = sum(pos.get(h, 0) + self.owed.get(h, 0.0) - self._foreign[h] for h in stocks)
        for f in futs:
            exp = self.defs[f].expiry
            exp = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
            g = math.exp(R * (exp.timestamp() - now / 1e9) / (365 * 86400))
            d += g * (pos.get(f, 0) + self.owed.get(f, 0.0))
        return d

    def _reconcile_groups(self, now):
        """Safety net: a group delta of >= 1 lot that lasts longer than hedge_wait (refused or missed
        hedge, partial fill) is owed on the stock leg with the most capacity."""
        for b, (stocks, futs) in self.groups.items():
            if any(now - self._inflight[h][1] < self.hedge_wait_ns for h in stocks + futs if h in self._inflight):
                self._resid_since.pop(b, None)
                continue
            d = self._group_delta(b, now)
            if self.band:
                lo, hi = self.band
                if abs(d) <= hi:
                    continue
                amt = d - math.copysign(lo, d)            # > 0: sell delta
                side = "ask" if amt > 0 else "bid"
                caps = {h: max(0.0, self._capacity(h, side)) for h in stocks}
                tot = sum(caps.values())
                if tot <= 0:
                    continue
                amt = math.copysign(min(abs(amt), tot), amt)
                for h in stocks:
                    self.owed[h] -= amt * caps[h] / tot
                self.stats["band"]["hedges"] += 1
                self.stats["band"]["lots"] += abs(amt)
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
        """Delta per lot within its group: exp(r tau) for a future, 1 for a stock or dual."""
        d = self.defs[inst]
        if _type(d) != "STOCK_FUTURE":
            return 1.0
        exp = d.expiry if d.expiry.tzinfo else d.expiry.replace(tzinfo=timezone.utc)
        return math.exp(R * (exp.timestamp() - now / 1e9) / (365 * 86400))

    def _band_room(self, inst, side, now):
        """Lots of a band quote that can fill without the group delta passing band_hi plus all the
        hedge room left in X / X_DUAL, counting our other band quotes on the same side as filled."""
        b = self._grp_of.get(inst)
        if b is None or not self.band:
            return float("inf")
        stocks, futs = self.groups[b]
        sgn = 1 if side == "bid" else -1
        hedge_side = "ask" if side == "bid" else "bid"
        cap = sum(max(0.0, self._capacity(h, hedge_side)) for h in stocks)
        pending = 0.0
        for i2 in stocks + futs:
            if i2 != inst:
                pending += getattr(self, "_batch_new", {}).get((i2, side), 0) * self._w(i2, now)
            oid = self._quotes.get((i2, side))
            if i2 != inst and oid is not None:
                o = self._ex.get_outstanding_orders(i2).get(oid)
                if o is not None:
                    pending += o.volume * self._w(i2, now)
        room = cap + self.band[1] - sgn * self._group_delta(b, now) - pending
        return max(0.0, room) / self._w(inst, now)

    def _used(self, now):
        while self._sent and self._sent[0] <= now - 1_000_000_000:
            self._sent.popleft()
        return len(self._sent)

    def _send(self, exchange, fn, *args, **kw):
        self._sent.append(now_ns(exchange))
        self._pc = None
        return fn(*args, **kw)

    def _positions(self):
        """get_positions(), cached within a pass; dropped after every order action and fill check."""
        if self._pc is None:
            self._pc = self._ex.get_positions()
        return self._pc

    def _process_fills(self, exchange, names):
        self._pc = None
        for n in names:
            for tr in exchange.poll_new_trades(n):
                q = tr.volume if tr.side == "bid" else -tr.volume
                if tr.order_id in self._hedge_ids:
                    self.owed[n] -= q
                    if self._inflight.get(n, (None,))[0] == tr.order_id:
                        del self._inflight[n]
                elif tr.order_id in self._take_plans:
                    module, plans, group = self._take_plans[tr.order_id]
                    self.stats[module]["fills"] += 1
                    self.stats[module]["lots"] += abs(q)
                    if self._ctx is not None:   # edge captured vs fair, per lot (sell above / buy below fair)
                        f = self.fair(n, self._ctx)
                        if f is not None:
                            self.stats[module]["edge_lots"] += (f - tr.price) * q
                    if plans:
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

    def _hedge_price(self, ctx, inst, side):
        q = ctx.best(inst, "ask" if side == "bid" else "bid")
        if not q:
            return None
        t = ctx.tick(inst)
        return round_to_tick(q[0] + self.slack, t, True) if side == "bid" else round_to_tick(q[0] - self.slack, t, False)

    # ---- main ----
    def on_tick(self, exchange):
        self._ex = exchange
        self._pc = None
        if self.defs is None:
            self._setup(exchange)
        now = now_ns(exchange)
        self.fair.update(exchange)
        self._process_fills(exchange, self.names)
        self._reconcile_groups(now)
        ctx = Ctx(exchange, self.defs, self.names, now)
        ctx.fv = lambda iid, c=ctx: self.fair(iid, c)
        self._ctx = ctx
        self._send_hedges(exchange, ctx, now)
        opps = [o for m in self.modules for o in m.opportunities(ctx)]
        self._takes(exchange, ctx, [o for o in opps if o.kind == "take"])
        self._maintain_quotes(exchange, ctx, [o for o in opps if o.kind == "quote"])

    def _batch(self, exchange):
        """Live behind the guard: order actions go out together, one round trip per batch."""
        if hasattr(exchange, "batch"):
            return exchange.batch()
        return _SyncBatch(exchange, on_action=lambda: setattr(self, "_pc", None))

    def _send_hedges(self, exchange, ctx, now):
        batch, sent = self._batch(exchange), []
        try:
            self._queue_hedges(exchange, ctx, now, batch, sent)
        finally:
            batch.flush()
            self._pc = None
        for inst, p in sent:
            r = p.result()
            if r.success:
                self._hedge_ids[r.order_id] = inst
                self._inflight[inst] = (r.order_id, now)
        if sent:
            self._process_fills(exchange, [inst for inst, _ in sent])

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
            side = "bid" if lots > 0 else "ask"
            # never send a hedge past the limit (it would disconnect, and be retried every tick)
            pos = self._positions().get(inst, 0)
            open_vol = sum(o.volume for o in exchange.get_outstanding_orders(inst).values() if o.side == side)
            lim = self._limit(inst)
            room = (lim - pos if side == "bid" else lim + pos) - open_vol
            lots = min(abs(lots), max(0, int(room))) * (1 if side == "bid" else -1)
            if lots == 0:
                continue
            px = self._hedge_price(ctx, inst, side)
            if px is None:
                continue
            self._sent.append(now_ns(exchange))
            sent.append((inst, batch.insert(inst, price=px, volume=abs(lots), side=side, order_type="ioc")))

    def _required_edge(self, module, inst, side):
        p = self._positions().get(inst, 0) * (1 if side == "bid" else -1)
        return max(0.0, module.min_edge * (1 + self.unwind * p / self.max_pos))

    def _exit_lots(self, module, inst, side):
        """Lots this trade may do at exit_edge: only what brings the position back towards 0."""
        if getattr(module, "exit_edge", None) is None:
            return 0
        return max(0, -self._positions().get(inst, 0) * (1 if side == "bid" else -1))

    def _takes(self, exchange, ctx, opps):
        mods = {m.name: m for m in self.modules}
        ranked = []
        for o in opps:
            m = mods[o.module]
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
        ranked.sort(key=lambda x: -x[0].edge)
        for o, exit_cap in ranked:
            now = now_ns(exchange)
            legs = max((len(p) for p in o.plans), default=0)
            if self._used(now) + 1 + legs > self.budget:
                break
            size = min(o.size, int(self._capacity(o.instrument, o.side)))
            if exit_cap is not None:
                size = min(size, exit_cap)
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
                for plan in o.plans or [[]]:
                    s = size
                    for h, r in plan:
                        hedge_side = "ask" if (r > 0) == (o.side == "bid") else "bid"
                        s = min(s, int(self._capacity(h, hedge_side) / abs(r)))
                    if s >= 1:
                        plan_ok, size = plan, s
                        break
            if plan_ok is None or size < 1:
                continue
            plans = [plan_ok] + [p for p in o.plans if p is not plan_ok] if o.plans else []
            if o.group:
                plans = o.plans
            r = self._send(exchange, exchange.insert_order, o.instrument, price=o.price, volume=size, side=o.side,
                           order_type="ioc")
            self.stats[o.module]["takes"] += 1
            self.stats[o.module]["edge_sum"] += o.edge
            if exit_cap is not None:
                self.stats[o.module]["exits"] += 1
            if r.success:
                self._take_plans[r.order_id] = (o.module, plans, o.group)
                self._process_fills(exchange, [o.instrument])
                self._send_hedges(exchange, Ctx(exchange, self.defs, self.names, now_ns(exchange)), now_ns(exchange))

    def _maintain_quotes(self, exchange, ctx, opps):
        batch, inserts = self._batch(exchange), []
        self._batch_new = {}
        try:
            self._queue_quotes(exchange, ctx, opps, batch, inserts)
        finally:
            batch.flush()
            self._batch_new = {}
            self._pc = None
        for key, o, p in inserts:
            r = p.result()
            if r.success:
                self._quotes[key] = r.order_id
                self._take_plans[r.order_id] = (o.module, o.plans, o.group)

    def _queue_quotes(self, exchange, ctx, opps, batch, inserts):
        """Decide every quote action and queue it on the batch (deletes before the inserts that
        replace them). A replacing insert is sized as if the old quote could still fill completely:
        live, the delete and insert are in flight together."""
        want = {}
        for o in sorted(opps, key=lambda o: -o.edge):
            want.setdefault((o.instrument, o.side), o)
        for key in list(self._quotes):
            if key not in want:
                want[key] = None
        for (inst, side), o in want.items():
            now = now_ns(exchange)
            if self._used(now) >= self.budget:
                return
            oid = self._quotes.get((inst, side))
            cur = exchange.get_outstanding_orders(inst).get(oid) if oid else None
            if oid and cur is None:
                del self._quotes[(inst, side)]
                oid = None
            size = 0
            if o is not None:
                size = min(o.size, int(self._capacity(inst, side, replacing_quote=True)))
                if o.band:
                    size = min(size, int(self._band_room(inst, side, now)))
                for h, r in (o.plans[0] if o.plans else []):
                    hedge_side = "ask" if (r > 0) == (side == "bid") else "bid"
                    size = min(size, int(self._capacity(h, hedge_side) / abs(r)))
            if size < 1:
                if cur:
                    self._sent.append(now)
                    batch.delete(inst, order_id=oid)
                    self._quotes.pop((inst, side), None)
                continue
            if cur and abs(cur.price - o.price) < 1e-9:
                if size != cur.volume:
                    if size > cur.volume:   # an in-flight fill + the new volume must fit: assume it all fills
                        size = max(cur.volume, size - cur.volume)
                    if size != cur.volume:
                        self._sent.append(now)
                        batch.amend(inst, order_id=oid, volume=size)
                continue
            if cur:
                size = min(size, int(self._capacity(inst, side)))   # counts the old quote as if it fills
                self._sent.append(now)
                batch.delete(inst, order_id=oid)
                self._quotes.pop((inst, side), None)
                if size < 1 or self._used(now) >= self.budget:
                    continue
            self._sent.append(now)
            self._batch_new[(inst, side)] = size
            inserts.append(((inst, side), o, batch.insert(inst, price=o.price, volume=size, side=side,
                                                          order_type="limit")))
