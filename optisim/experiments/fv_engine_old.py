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
    """X_YYYYMM_F vs fair S*exp(r*tau); hedge in X or X_DUAL (best price first), ratio exp(r*tau)."""
    name = "stock_futures"

    def __init__(self, min_edge=0.10):
        self.min_edge = min_edge

    def setup(self, defs):
        self.futs = [(n, defs[n].base_instrument_id) for n in defs
                     if _type(defs[n]) == "STOCK_FUTURE" and defs[n].base_instrument_id in defs]
        self.hedges = {b: [h for h in (b, b + "_DUAL") if h in defs] for _, b in self.futs}
        self.inputs = sorted({f for f, _ in self.futs} | {h for hs in self.hedges.values() for h in hs})

    def opportunities(self, ctx):
        out = []
        for f, base in self.futs:
            g = math.exp(R * ctx.tau(f))
            fb, fa = ctx.best(f, "bid"), ctx.best(f, "ask")
            # buy the future, sell the stock (at its best bid, over X and X_DUAL)
            bids = sorted((x for x in ((h, ctx.best(h, "bid")) for h in self.hedges[base]) if x[1]),
                          key=lambda x: -x[1][0])
            if fa and bids:
                edge = bids[0][1][0] * g - fa[0]
                if edge > 0:
                    out.append(Opp(self.name, f, "bid", fa[0], min(fa[1], int(bids[0][1][1] / g)), edge,
                                   [[(h, g)] for h, _ in bids]))
            asks = sorted((x for x in ((h, ctx.best(h, "ask")) for h in self.hedges[base]) if x[1]),
                          key=lambda x: x[1][0])
            if fb and asks:
                edge = fb[0] - asks[0][1][0] * g
                if edge > 0:
                    out.append(Opp(self.name, f, "ask", fb[0], min(fb[1], int(asks[0][1][1] / g)), edge,
                                   [[(h, g)] for h, _ in asks]))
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


MODULES = {m.name: m for m in (DualArb, DualMM, StockFutures, EtfFutures, IndexBasket, PutCallParity, SmallMM)}


# =========================================================================================
# Allocator
# =========================================================================================
# First-draft live defaults (from the busy-hours sweeps and 20-minute smoke tests; not tuned yet).
# small_mm is left out: it lost money in the smoke test.
DEFAULT_MODULES = {
    "dual_arb": dict(min_edge=0.05),
    "dual_mm": dict(min_edge=0.08, skew=0.003, size=10),
    "stock_futures": dict(min_edge=0.10),
    "etf_futures": dict(min_edge=0.05),
    "index_basket": dict(min_edge=0.20),
    "pcp": dict(min_edge=0.20),
}


class FVEngine:
    def __init__(self, modules=None, position_limit=30, max_actions_per_s=20, hedge_slack=0.05, unwind=1.0,
                 hedge_wait_ms=200):
        """modules: None (DEFAULT_MODULES), a comma-separated string of module names (with default
        params, e.g. "dual_arb,stock_futures" from the live runner's --param modules=...), a list of
        Module instances, or {module name: kwargs}."""
        if modules is None:
            modules = DEFAULT_MODULES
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
        self._sent = deque()
        self.owed = defaultdict(float)       # instrument -> lots still to trade for hedges (signed)
        self._take_plans = {}                # order id -> (module, plans) for orders whose fills need hedging
        self._hedge_ids = {}                 # hedge order id -> instrument
        self._inflight = {}                  # instrument -> (order id, sent ns) of the last hedge IOC
        self._quotes = {}                    # (instrument, side) -> order id
        self.defs = None
        self.stats = defaultdict(lambda: defaultdict(float))   # module -> counters

    # ---- bookkeeping ----
    def _setup(self, exchange):
        self.defs = exchange.get_instruments()
        for m in self.modules:
            m.setup(self.defs)
        self.names = sorted({n for m in self.modules for n in m.inputs})

    def _used(self, now):
        while self._sent and self._sent[0] <= now - 1_000_000_000:
            self._sent.popleft()
        return len(self._sent)

    def _send(self, exchange, fn, *args, **kw):
        self._sent.append(now_ns(exchange))
        return fn(*args, **kw)

    def _process_fills(self, exchange, names):
        for n in names:
            for tr in exchange.poll_new_trades(n):
                q = tr.volume if tr.side == "bid" else -tr.volume
                if tr.order_id in self._hedge_ids:
                    self.owed[n] -= q
                    if self._inflight.get(n, (None,))[0] == tr.order_id:
                        del self._inflight[n]
                elif tr.order_id in self._take_plans:
                    module, plans = self._take_plans[tr.order_id]
                    self.stats[module]["fills"] += 1
                    self.stats[module]["lots"] += abs(q)
                    if plans:
                        self._assign_hedge(q, plans)

    def _assign_hedge(self, q, plans):
        """Owe -q*ratio on the first plan whose legs all have capacity; else on the first plan."""
        for plan in plans:
            if all(self._capacity(h, "bid" if -q * r > 0 else "ask") >= abs(q * r) for h, r in plan):
                break
        else:
            plan = plans[0]
        for h, r in plan:
            self.owed[h] -= q * r

    def _capacity(self, inst, side):
        """Lots that can still be added on 'side' with the worst case (position + owed hedges + open
        orders on that side, excluding our quote on that side, which gets replaced) within max_pos."""
        pos = self._ex.get_positions().get(inst, 0) + self.owed.get(inst, 0.0)
        quote = self._quotes.get((inst, side))
        open_vol = sum(o.volume for oid, o in self._ex.get_outstanding_orders(inst).items()
                       if o.side == side and oid != quote)
        return self.max_pos - pos - open_vol if side == "bid" else self.max_pos + pos - open_vol

    def _hedge_price(self, ctx, inst, side):
        q = ctx.best(inst, "ask" if side == "bid" else "bid")
        if not q:
            return None
        t = ctx.tick(inst)
        return round_to_tick(q[0] + self.slack, t, True) if side == "bid" else round_to_tick(q[0] - self.slack, t, False)

    # ---- main ----
    def on_tick(self, exchange):
        self._ex = exchange
        if self.defs is None:
            self._setup(exchange)
        now = now_ns(exchange)
        self._process_fills(exchange, self.names)
        ctx = Ctx(exchange, self.defs, self.names, now)
        self._send_hedges(exchange, ctx, now)
        opps = [o for m in self.modules for o in m.opportunities(ctx)]
        self._takes(exchange, ctx, [o for o in opps if o.kind == "take"])
        self._maintain_quotes(exchange, ctx, [o for o in opps if o.kind == "quote"])

    def _send_hedges(self, exchange, ctx, now):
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
            px = self._hedge_price(ctx, inst, side)
            if px is None:
                continue
            r = self._send(exchange, exchange.insert_order, inst, price=px, volume=abs(lots), side=side,
                           order_type="ioc")
            if r.success:
                self._hedge_ids[r.order_id] = inst
                self._inflight[inst] = (r.order_id, now)
                self._process_fills(exchange, [inst])

    def _required_edge(self, module, inst, side):
        p = self._ex.get_positions().get(inst, 0) * (1 if side == "bid" else -1)
        return max(0.0, module.min_edge * (1 + self.unwind * p / self.max_pos))

    def _takes(self, exchange, ctx, opps):
        mods = {m.name: m for m in self.modules}
        ranked = sorted((o for o in opps if o.edge > self._required_edge(mods[o.module], o.instrument, o.side)),
                        key=lambda o: -o.edge)
        for o in ranked:
            now = now_ns(exchange)
            legs = max((len(p) for p in o.plans), default=0)
            if self._used(now) + 1 + legs > self.budget:
                break
            size = min(o.size, int(self._capacity(o.instrument, o.side)))
            plan_ok = None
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
            r = self._send(exchange, exchange.insert_order, o.instrument, price=o.price, volume=size, side=o.side,
                           order_type="ioc")
            self.stats[o.module]["takes"] += 1
            self.stats[o.module]["edge_sum"] += o.edge
            if r.success:
                self._take_plans[r.order_id] = (o.module, plans)
                self._process_fills(exchange, [o.instrument])
                self._send_hedges(exchange, Ctx(exchange, self.defs, self.names, now_ns(exchange)), now_ns(exchange))

    def _maintain_quotes(self, exchange, ctx, opps):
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
                size = min(o.size, int(self._capacity(inst, side)))
                for h, r in (o.plans[0] if o.plans else []):
                    hedge_side = "ask" if (r > 0) == (side == "bid") else "bid"
                    size = min(size, int(self._capacity(h, hedge_side) / abs(r)))
            if size < 1:
                if cur:
                    self._send(exchange, exchange.delete_order, inst, order_id=oid)
                    self._quotes.pop((inst, side), None)
                continue
            if cur and abs(cur.price - o.price) < 1e-9:
                if size != cur.volume:
                    if size > cur.volume:   # an in-flight fill + the new volume must fit: assume it all fills
                        size = max(cur.volume, size - cur.volume)
                    if size != cur.volume:
                        self._send(exchange, exchange.amend_order, inst, order_id=oid, volume=size)
                continue
            if cur:
                if self._used(now) + 2 > self.budget:
                    self._send(exchange, exchange.delete_order, inst, order_id=oid)
                    self._quotes.pop((inst, side), None)
                    continue
                self._send(exchange, exchange.delete_order, inst, order_id=oid)
                self._quotes.pop((inst, side), None)
                size = min(size, int(self._capacity(inst, side)))   # fresh: fills may have landed
                if size < 1:
                    continue
            r = self._send(exchange, exchange.insert_order, inst, price=o.price, volume=size, side=side,
                           order_type="limit")
            if r.success:
                self._quotes[(inst, side)] = r.order_id
                self._take_plans[r.order_id] = (o.module, o.plans)
