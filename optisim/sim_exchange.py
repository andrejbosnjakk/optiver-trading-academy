"""SimExchange: replays the historical order feed and mimics optibook.synchronous_client.Exchange.

Time model
----------
The sim has a clock (self._now, ns). The backtest driver advances it to each tick and calls the
strategy. Every order action (insert/amend/delete/delete_orders) blocks like the real synchronous
client: the sim first replays all historical events up to now + latency, then applies the action
at that time and returns. So each blocking call costs `latency_ms` of simulated time, and anything
that happened in the market meanwhile is applied first. Getters (book, positions, trades) are free.
"""
import math
import numbers
from collections import deque
from datetime import datetime, timezone

from .book import Book
from .common_types import Order, OrderStatus, PriceBook, PriceVolume, Trade, TradeTick
from .data import AMENDED, ASK, BID, CANCELLED, FILL, NEW, PARTIAL_FILL, SIDE_NAMES, SIDES, TRADE, from_ticks
from .exchange_responses import AmendOrderResponse, DeleteOrderResponse, InsertOrderResponse
from .common_types import InstrumentType
from .instruments import INTEREST_RATE, definitions
from .strategies.option_valuation import OptionValuation

# Exchange rules
POSITION_LIMIT = 100
MAX_OUTSTANDING_VOLUME = 200
MAX_ACTIONS_PER_SECOND = 25
DELTA_LIMIT = 100
DELTA_GRACE_NS = 10 * 10**9
DELTA_CLOSE_FRACTION = 0.10
DELTA_PENALTY_PCT = 0.02

ORDER_TYPE_LIMIT, ORDER_TYPE_IOC = "limit", "ioc"
_CHUNK = 1_000_000
_INF = float("inf")
# per_underlying_hedged as seen live (logs9-19): value = own position + sum of weight * linked position; |value| > 100
# -> the exchange immediately cuts the contributing positions to 90 at 2% worse than fair. ("mid", beta): weight =
# beta * mid_linked / mid_own (fitted on notices: runs/latest_20261206/deploy18_delta_audit.py); a number: exact.
HEDGED_LINKS = {"MU": (("UBER", ("mid", 0.81)),), "PLTR": (("SNDK", ("mid", 1.0974)),),
                "TSLA": (("OB5X_ETF", 2.2453889 * 0.0625),) + tuple((f"OB5X_2027{m}_F", 2.2453889 * 0.25)
                                                                    for m in ("03", "06", "09")),
                "NVDA": (("OB5X_ETF", 0.9532062 * 0.0625),) + tuple((f"OB5X_2027{m}_F", 0.9532062 * 0.25)
                                                                    for m in ("03", "06", "09")),
                "AAPL": (("OB5X_ETF", 0.129 * 0.0625),) + tuple((f"OB5X_2027{m}_F", 0.129 * 0.25)
                                                               for m in ("03", "06", "09"))}
# OB5X futures 0.25 index units a lot (live22 TSLA notices); OB5X options (0.25 x delta) are not modelled here
HEDGED_LIMIT, HEDGED_TARGET = 100, 90
_OUR_ID_BASE = 10**12  # our order ids / trade ids live far away from historical ids


def _dt(ns):
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc)


def _is_pos_int(v):
    return isinstance(v, numbers.Integral) and not isinstance(v, bool) and v > 0


class _OurOrder:
    __slots__ = ("order_id", "inst", "side", "tick", "key", "volume", "order_type", "ahead", "seq")

    def __init__(self, order_id, inst, side, tick, volume, order_type, seq):
        self.order_id = order_id
        self.inst = inst
        self.side = side
        self.tick = tick
        self.key = -tick if side == BID else tick
        self.volume = volume
        self.order_type = order_type
        self.ahead = []   # historical order ids that were resting at our price when we joined
        self.seq = seq


class _OrderFeed:
    """The public per-order feed, as optibook's InfoClient.poll_new_orders gives it live (new, cancelled,
    fill, partialFill, amended rows of every participant, historical ones only here). An instrument is
    buffered from its first poll on; rows are converted lazily up to the current replay position."""
    ACTION_NAMES = {NEW: "new", PARTIAL_FILL: "partialFill", FILL: "fill", CANCELLED: "cancelled", AMENDED: "amended"}

    def __init__(self, sim):
        self._sim = sim
        self._scan = None       # global event index scanned so far
        self._buf = {}          # inst code -> [Order]

    def poll_new_orders(self, instrument_id):
        sim = self._sim
        c = sim._code.get(instrument_id)
        if c is None:
            return []
        cur = sim._ev_pos - sim._cn + sim._ci   # _ev_pos is the end of the current chunk
        if self._scan is None:
            self._scan = cur
        if c not in self._buf:
            self._buf[c] = []
        if cur > self._scan:
            ev = sim._ev
            sl = slice(self._scan, cur)
            ts, inst, oid, tick, vol, side, act, ioc = (ev[k][sl].tolist() for k in
                                                         ("ts", "inst", "oid", "tick", "vol", "side", "action", "ioc"))
            buf, names = self._buf, sim.instruments
            for j in range(len(ts)):
                b = buf.get(inst[j])
                if b is None or act[j] == TRADE:
                    continue
                b.append(Order(instrument_id=names[inst[j]], order_id=oid[j], price=from_ticks(tick[j]),
                               volume=vol[j], side="bid" if side[j] == BID else "ask", username="",
                               action=self.ACTION_NAMES[act[j]], order_type="ioc" if ioc[j] else "limit",
                               timestamp=datetime.fromtimestamp(ts[j] / 1e9, tz=timezone.utc)))
            self._scan = cur
        out, self._buf[c] = self._buf[c], []
        return out


class _NoOrderFeed:
    """What the live client gives: optibook's Exchange subscribes its InfoClient to price books only
    (book_update_type=["price"]), so poll_new_orders is always empty (logs8, 6 Dec)."""

    def poll_new_orders(self, instrument_id):
        return []


class _OptionDeltaContext:
    """Public book and event clock for the same valuation used by the strategy."""

    def __init__(self, exchange, now):
        self.exchange, self.defs, self.now = exchange, exchange.defs, now

    def best(self, instrument, side, exclude_own=False):
        # The historical book already excludes the account's own resting orders.
        level = self.exchange.book.best(self.exchange._code[instrument], SIDES[side])
        return (from_ticks(level[0]), level[1]) if level else None

    def tau(self, instrument):
        return self.exchange._tau(self.defs[instrument], self.now)


class SimExchange:
    def __init__(self, events, latency_ms=5.0, max_nr_trade_history=100, instrument_defs=None, option_vol=3.0,
                 order_feed=False, hedged_limits=False):
        """order_feed: expose the public per-order feed (_i.poll_new_orders) like an order-subscribed client.
        False (default) = what the live Exchange gives: aggregated price books and trade ticks only."""
        self.instruments = list(events["instruments"])
        self.defs = instrument_defs or definitions(self.instruments)
        replay_defs = {name: self.defs[name] for name in self.instruments}
        self._option_risk = OptionValuation(replay_defs, option_vol, INTEREST_RATE)
        self._tick_mult = [round(self.defs[n].tick_size * 100) for n in self.instruments]  # in 0.01 units
        self._code = {n: i for i, n in enumerate(self.instruments)}
        n_inst = len(self.instruments)
        self.latency_ns = int(round(latency_ms * 1e6))
        self.book = Book(n_inst)
        self._public_book_ns = [None] * n_inst

        # event stream, consumed in chunks of python lists (much faster to index than numpy)
        self._ev = events
        self._ev_n = len(events["ts"])
        self._ev_pos = 0          # start of the current chunk in the arrays
        self._c = None
        self._ci = self._cn = 0
        self.events_processed = 0
        self._now = int(events["ts"][0]) if self._ev_n else 0

        # our state
        self._connected = True
        self._ours = [[[], []] for _ in range(n_inst)]   # [inst][side] -> our resting orders, best first
        self._by_id = {}
        self._next_id = _OUR_ID_BASE
        self._next_trade_id = _OUR_ID_BASE
        self._seq = 0
        self._pos = [0] * n_inst
        self._cash = [0.0] * n_inst
        self._trade_hist = [deque(maxlen=max_nr_trade_history) for _ in range(n_inst)]
        self._trade_cnt = [0] * n_inst
        self._trade_polled = [0] * n_inst
        self._tick_hist = [deque(maxlen=max_nr_trade_history) for _ in range(n_inst)]
        self._tick_cnt = [0] * n_inst
        self._tick_polled = [0] * n_inst
        self._ltp = [None] * n_inst
        self._last_mid = [None] * n_inst
        self._action_times = deque()
        self._i = _OrderFeed(self) if order_feed else _NoOrderFeed()   # like optibook's exchange._i

        # delta is netted per instrument_group (X, X_DUAL, X futures and X options share one delta)
        group_name = [self.defs[n].instrument_group or n for n in self.instruments]
        unders = sorted(set(group_name))
        self._under_names = unders
        self._group_of = [unders.index(g) for g in group_name]
        self._pb_cache = [None] * n_inst
        self._group_members = [[i for i, g in enumerate(self._group_of) if g == u] for u in range(len(unders))]
        self._breach_since = [None] * len(unders)
        self._next_timer = _INF

        self.violations = {"position_limit": 0, "outstanding_volume_limit": 0, "rate_limit": 0,
                           "delta_penalty": 0, "disconnects": 0}
        # hedged_limits: model per_underlying_hedged (HEDGED_LINKS) on every own fill
        self._hedged = {}
        if hedged_limits:
            code = {n: i for i, n in enumerate(self.instruments)}
            for own, links in HEDGED_LINKS.items():
                if own in code and any(l in code for l, _ in links):
                    self._hedged[code[own]] = [(code[l], w) for l, w in links if l in code]
            self.violations["hedged_cut"] = 0
            self.hedged_cost = 0.0
            self.hedged_cuts_by = {}
            self.hedged_listener = None      # callable(ts, stock): the live notification (guard._hedged_reports)
        self.fills_log = []    # tuples, see FILL_COLUMNS
        self.actions_log = []  # tuples, see ACTION_COLUMNS

    FILL_COLUMNS = ["timestamp_ns", "instrument_id", "side", "price", "volume", "liquidity",
                    "order_id", "trade_id", "cause_order_id", "position_after"]
    ACTION_COLUMNS = ["sent_ns", "effective_ns", "action", "instrument_id", "order_id", "side", "price",
                      "volume", "order_type", "success", "error_reason"]

    # =====================================================================================
    # Replay
    # =====================================================================================
    def _next_chunk(self):
        if self._ev_pos >= self._ev_n:
            return False
        a, b = self._ev_pos, min(self._ev_pos + _CHUNK, self._ev_n)
        ev = self._ev
        self._c = tuple(ev[k][a:b].tolist() for k in ("ts", "inst", "oid", "tick", "vol", "side", "action", "ioc"))
        self._ci, self._cn = 0, b - a
        self._ev_pos = b
        return True

    def _advance_to(self, t):
        """Apply every historical event (and due timers) with timestamp <= t."""
        book = self.book
        ours = self._ours
        while True:
            if self._ci >= self._cn and not self._next_chunk():
                break
            ts_l, inst_l, oid_l, tick_l, vol_l, side_l, act_l, ioc_l = self._c
            i, n = self._ci, self._cn
            start = i
            while i < n:
                ts = ts_l[i]
                if ts > t:
                    break
                if ts >= self._next_timer:
                    self._fire_timers(ts)
                a = act_l[i]
                inst = inst_l[i]
                if a == NEW:
                    side = side_l[i]
                    taken = 0
                    if ours[inst][1 - side]:
                        taken = self._passive_fills(ts, inst, side, tick_l[i], vol_l[i], oid_l[i])
                    if not ioc_l[i]:
                        self._public_book_ns[inst] = ts
                        book.add(oid_l[i], inst, side, tick_l[i], vol_l[i])
                        if taken:
                            book.consume(oid_l[i], taken)
                elif a == TRADE:
                    self._public_trade(ts, inst, tick_l[i], vol_l[i], side_l[i], oid_l[i])
                elif not ioc_l[i]:
                    self._public_book_ns[inst] = ts
                    book.update(oid_l[i], vol_l[i])
                i += 1
            self.events_processed += i - start
            self._ci = i
            if i < n:
                break
        if t >= self._next_timer:
            self._fire_timers(t)

    def _public_trade(self, ts, inst, tick, vol, aggr_side, trade_id):
        self._ltp[inst] = tick
        self._tick_hist[inst].append((ts, tick, vol, aggr_side, trade_id))
        self._tick_cnt[inst] += 1

    # =====================================================================================
    # Matching
    # =====================================================================================
    def _ahead_volume(self, o):
        book = self.book
        alive = [x for x in o.ahead if x in book.orders]
        if len(alive) != len(o.ahead):
            o.ahead = alive
        return sum(book.effective(x) for x in alive)

    def _passive_fills(self, ts, inst, in_side, in_tick, in_vol, in_oid):
        """A historical order arrives on in_side; fill our resting orders on the other side it crosses.

        Our fill = max(0, incoming volume - historical volume at better prices - volume ahead of us
        at our price - our own volume with higher priority), capped by our remaining volume.
        Returns the total volume we took from the incoming order.
        """
        our_side = 1 - in_side
        book = self.book
        our_ahead = 0
        fills = []
        for o in self._ours[inst][our_side]:   # best first
            if (in_tick > o.tick) if our_side == BID else (in_tick < o.tick):
                break
            avail = in_vol - book.volume_better_than(inst, our_side, o.key) - self._ahead_volume(o) - our_ahead
            our_ahead += o.volume
            if avail > 0:
                fills.append((o, min(avail, o.volume)))
        taken = 0
        for o, q in fills:
            self._fill(ts, o, o.tick, q, "passive", in_oid)
            taken += q
        return taken

    def _match_aggressive(self, o):
        """Match our order against the historical book (best price first, time priority)."""
        book = self.book
        opp = 1 - o.side
        lv_map = book.levels[o.inst][opp]
        for key in list(book.keys[o.inst][opp]):
            if o.volume <= 0:
                break
            tick = -key if opp == BID else key
            if (tick > o.tick) if o.side == BID else (tick < o.tick):
                break
            lv = lv_map[key]
            if lv.total <= 0:
                continue
            for hid in list(lv.orders):
                eff = book.effective(hid)
                if eff <= 0:
                    continue
                q = min(eff, o.volume)
                book.consume(hid, q)
                self._fill(self._now, o, tick, q, "aggressive", hid)
                if o.volume <= 0:
                    break

    def _fill(self, ts, o, tick, qty, liquidity, cause):
        inst = o.inst
        sgn = 1 if o.side == BID else -1
        price = from_ticks(tick)
        self._pos[inst] += sgn * qty
        self._cash[inst] -= sgn * qty * price
        o.volume -= qty
        self.book.version[inst] += 1
        if o.volume <= 0 and o.order_id in self._by_id:
            self._remove(o)
        trade_id = self._next_trade_id
        self._next_trade_id += 1
        tr = Trade()
        tr.timestamp, tr.order_id, tr.trade_id = _dt(ts), o.order_id, trade_id
        tr.instrument_id, tr.price, tr.volume, tr.side = self.instruments[inst], price, qty, SIDE_NAMES[o.side]
        self._trade_hist[inst].append(tr)
        self._trade_cnt[inst] += 1
        aggr = o.side if liquidity == "aggressive" else 1 - o.side
        self._public_trade(ts, inst, tick, qty, aggr, trade_id)
        self.fills_log.append((ts, self.instruments[inst], SIDE_NAMES[o.side], price, qty, liquidity,
                               o.order_id, trade_id, cause, self._pos[inst]))
        self._check_delta(inst, ts)
        if self._hedged:
            self._check_hedged(ts)

    def _hedged_weights(self, own):
        out = []
        for linked, w in self._hedged[own]:
            if isinstance(w, tuple):
                m_own, m_link = self._mid(own), self._mid(linked)
                if not m_own or not m_link:
                    return None
                w = w[1] * m_link / m_own
            out.append((linked, w))
        return out

    def _check_hedged(self, ts):
        """Cut every breached value back to HEDGED_TARGET, contributions reduced in proportion, at 2% worse
        than mid (a single-sided booking, like the live exchange's forced reduction)."""
        for own in self._hedged:
            weights = self._hedged_weights(own)
            if weights is None:
                continue
            legs = [(own, 1.0)] + weights
            value = sum(self._pos[i] * w for i, w in legs)
            if abs(value) <= HEDGED_LIMIT:
                continue
            self.violations["hedged_cut"] += 1
            name = self.instruments[own]
            self.hedged_cuts_by[name] = self.hedged_cuts_by.get(name, 0) + 1
            if self.hedged_listener is not None:
                self.hedged_listener(ts, name)
            sgn = 1 if value > 0 else -1
            excess = abs(value) - HEDGED_TARGET
            same = [(i, w) for i, w in legs if sgn * self._pos[i] * w > 0]
            total = sum(sgn * self._pos[i] * w for i, w in same)
            for i, w in same:
                q = min(abs(self._pos[i]), int(math.ceil(excess * (sgn * self._pos[i] * w) / total / w - 1e-9)))
                if q <= 0:
                    continue
                mid = self._mid(i)
                price = mid * (1 - DELTA_PENALTY_PCT) if sgn > 0 else mid * (1 + DELTA_PENALTY_PCT)
                self._pos[i] -= sgn * q
                self._cash[i] += sgn * q * price
                self.hedged_cost += q * mid * DELTA_PENALTY_PCT
                self.fills_log.append((ts, self.instruments[i], "ask" if sgn > 0 else "bid", price, q,
                                       "penalty", -1, -1, -1, self._pos[i]))

    # =====================================================================================
    # Delta penalty
    # =====================================================================================
    def _delta_unit(self, i, ts=None):
        """Delta of one lot of instrument i in units of its group's underlying (stock / index)."""
        d = self.defs[self.instruments[i]]
        t = d.instrument_type
        if t in (InstrumentType.STOCK_FUTURE, InstrumentType.INDEX_FUTURE):
            return math.exp(d.interest_rate * self._tau(d))
        if t == InstrumentType.INDEX_TRACKING_ETF:
            return d.etf_multiplier
        if t in (InstrumentType.STOCK_OPTION, InstrumentType.INDEX_OPTION):
            ctx = _OptionDeltaContext(self, self._now if ts is None else ts)
            delta = self._option_risk.mark(self.instruments[i], ctx)["delta"]
            if delta is not None:
                return delta
            return 0.5 if d.option_kind.name == "CALL" else -0.5
        return 1.0

    def _tau(self, d, ts=None):
        expiry = d.expiry if d.expiry.tzinfo else d.expiry.replace(tzinfo=timezone.utc)
        now = self._now if ts is None else ts
        return (expiry.timestamp() - now / 1e9) / (365 * 86400)

    def _delta(self, g, ts=None):
        return sum(self._pos[i] * self._delta_unit(i, ts) for i in self._group_members[g] if self._pos[i])

    def _check_delta(self, inst, ts):
        g = self._group_of[inst]
        if abs(self._delta(g, ts)) >= DELTA_LIMIT:
            if self._breach_since[g] is None:
                self._breach_since[g] = ts
        else:
            self._breach_since[g] = None
        self._reset_timer()

    def _reset_timer(self):
        due = [b + DELTA_GRACE_NS for b in self._breach_since if b is not None]
        self._next_timer = min(due) if due else _INF

    def _fire_timers(self, upto):
        while self._next_timer <= upto:
            for g, since in enumerate(self._breach_since):
                if since is not None and since + DELTA_GRACE_NS <= upto:
                    self._delta_penalty(g, since + DELTA_GRACE_NS)
            self._reset_timer()

    def _delta_penalty(self, g, ts):
        """Force-close 10% of the delta at 2% worse than mid, from the largest same-sign positions
        (stocks, duals, futures, ETF; not options). Quantities are in each instrument's own lots."""
        delta = self._delta(g, ts)
        if abs(delta) < DELTA_LIMIT and any(
            self._pos[i] and self.instruments[i] in self._option_risk.sources for i in self._group_members[g]
        ):
            self._breach_since[g] = None
            return
        self.violations["delta_penalty"] += 1
        sgn = 1 if delta > 0 else -1
        to_close = abs(delta) * DELTA_CLOSE_FRACTION          # in delta units
        linear = [i for i in self._group_members[g] if self.defs[self.instruments[i]].instrument_type
                  not in (InstrumentType.STOCK_OPTION, InstrumentType.INDEX_OPTION)]
        units = {i: self._delta_unit(i, ts) for i in linear}
        members = sorted(linear, key=lambda i: -sgn * self._pos[i] * units[i])
        for inst in members:
            if to_close < 1e-9:
                break
            q = min(int(math.floor(to_close / units[inst] + 1e-9)) or 1, max(0, sgn * self._pos[inst]))
            if q <= 0:
                continue
            mid = self._mid(inst)
            price = mid * (1 - DELTA_PENALTY_PCT) if sgn > 0 else mid * (1 + DELTA_PENALTY_PCT)
            # a single-sided booking: changes position and cash, but is not one of our trades
            self._pos[inst] -= sgn * q
            self._cash[inst] += sgn * q * price
            self.fills_log.append((ts, self.instruments[inst], "ask" if sgn > 0 else "bid", price, q,
                                   "penalty", -1, -1, -1, self._pos[inst]))
            to_close -= q * units[inst]
        # still breached -> the 10s clock restarts now
        self._breach_since[g] = ts if abs(self._delta(g, ts)) >= DELTA_LIMIT else None

    # =====================================================================================
    # Order bookkeeping / limits
    # =====================================================================================
    def _rest(self, o):
        self.book.version[o.inst] += 1
        o.ahead = self.book.order_ids_at(o.inst, o.side, o.key)
        lst = self._ours[o.inst][o.side]
        lst.append(o)
        lst.sort(key=lambda x: (x.key, x.seq))
        self._by_id[o.order_id] = o

    def _remove(self, o):
        self.book.version[o.inst] += 1
        self._ours[o.inst][o.side].remove(o)
        del self._by_id[o.order_id]

    def _open_volume(self, inst, side):
        return sum(o.volume for o in self._ours[inst][side])

    def _limit_violation(self, inst, side, extra):
        """Return the name of the violated limit if 'extra' more lots on 'side' were added."""
        open_b, open_a = self._open_volume(inst, BID), self._open_volume(inst, ASK)
        if open_b + open_a + extra > MAX_OUTSTANDING_VOLUME:
            return "outstanding_volume_limit"
        if side == BID and self._pos[inst] + open_b + extra > POSITION_LIMIT:
            return "position_limit"
        if side == ASK and self._pos[inst] - open_a - extra < -POSITION_LIMIT:
            return "position_limit"
        return None

    def _disconnect(self, ts, reason, violation=True):
        if violation:
            self.violations["disconnects"] += 1
        self._connected = False
        for o in list(self._by_id.values()):
            self._remove(o)
            self.actions_log.append((ts, ts, "deleted_by_disconnect", self.instruments[o.inst], o.order_id,
                                     SIDE_NAMES[o.side], from_ticks(o.tick), o.volume, o.order_type, True, reason))

    def _begin_action(self):
        """Common prologue of every order action: wait latency, then apply the rate limit.

        Returns (sent_ns, error_or_None)."""
        sent = self._now
        eff = sent + self.latency_ns
        self._advance_to(eff)
        self._now = eff
        at = self._action_times
        while at and at[0] <= eff - 10**9:
            at.popleft()
        at.append(eff)
        if len(at) > MAX_ACTIONS_PER_SECOND:
            self.violations["rate_limit"] += 1
            self._disconnect(eff, "rate limit")
            return sent, "rate limit exceeded: disconnected"
        return sent, None

    def _log_action(self, sent, action, instrument_id, order_id, side, price, volume, order_type, ok, err):
        self.actions_log.append((sent, self._now, action, instrument_id, order_id, side, price, volume,
                                 order_type, ok, err))

    # =====================================================================================
    # Public API -- mirrors optibook.synchronous_client.Exchange
    # =====================================================================================
    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._disconnect(self._now, "client disconnect", violation=False)

    def insert_order(self, instrument_id, *, price, volume, side, order_type=ORDER_TYPE_LIMIT) -> InsertOrderResponse:
        assert self.is_connected(), "Cannot call function until connected. Call connect() first"
        assert side in SIDES, f"Invalid value ({side}) for parameter 'side'."
        assert order_type in (ORDER_TYPE_LIMIT, ORDER_TYPE_IOC), "order_type must be one of ['limit', 'ioc']"
        sent, err = self._begin_action()

        def done(ok, oid, err):
            self._log_action(sent, "insert", instrument_id, oid, side, price, volume, order_type, ok, err)
            return InsertOrderResponse(success=ok, order_id=oid, error_reason=err)

        if err:
            return done(False, None, err)
        inst = self._code.get(instrument_id)
        if inst is None:
            return done(False, None, f"unknown instrument {instrument_id}")
        if not _is_pos_int(volume):
            return done(False, None, "volume must be a positive integer")
        volume = int(volume)
        tick = round(price * 100)
        if abs(price * 100 - tick) > 1e-6 or tick % self._tick_mult[inst]:
            return done(False, None, f"price is not a multiple of the tick size {self.defs[instrument_id].tick_size}")
        s = SIDES[side]
        viol = self._limit_violation(inst, s, volume)
        if viol:
            self.violations[viol] += 1
            self._disconnect(self._now, viol)
            return done(False, None, f"{viol} breached: disconnected")

        oid = self._next_id
        self._next_id += 1
        self._seq += 1
        o = _OurOrder(oid, inst, s, tick, volume, order_type, self._seq)
        self._match_aggressive(o)
        if order_type == ORDER_TYPE_LIMIT and o.volume > 0:
            self._rest(o)
        return done(True, oid, None)

    def amend_order(self, instrument_id, *, order_id, volume) -> AmendOrderResponse:
        """Change the remaining volume of a resting order; it keeps its queue priority."""
        assert self.is_connected(), "Cannot call function until connected. Call connect() first"
        sent, err = self._begin_action()
        o = self._by_id.get(order_id)

        def done(ok, err):
            self._log_action(sent, "amend", instrument_id, order_id, SIDE_NAMES[o.side] if o else None,
                             from_ticks(o.tick) if o else None, volume, ORDER_TYPE_LIMIT, ok, err)
            return AmendOrderResponse(success=ok, error_reason=err)

        if err:
            return done(False, err)
        if o is None or self.instruments[o.inst] != instrument_id:
            return done(False, "order not found")
        if not _is_pos_int(volume):
            return done(False, "volume must be a positive integer")
        volume = int(volume)
        if volume > o.volume:
            viol = self._limit_violation(o.inst, o.side, volume - o.volume)
            if viol:
                self.violations[viol] += 1
                self._disconnect(self._now, viol)
                return done(False, f"{viol} breached: disconnected")
        o.volume = volume
        self.book.version[o.inst] += 1
        return done(True, None)

    def delete_order(self, instrument_id, *, order_id) -> DeleteOrderResponse:
        assert self.is_connected(), "Cannot call function until connected. Call connect() first"
        sent, err = self._begin_action()
        o = self._by_id.get(order_id)
        if not err and (o is None or self.instruments[o.inst] != instrument_id):
            err = "order not found"
        if not err:
            self._remove(o)
        self._log_action(sent, "delete", instrument_id, order_id, None, None, None, None, err is None, err)
        return DeleteOrderResponse(success=err is None, error_reason=err)

    def delete_orders(self, instrument_id) -> None:
        assert self.is_connected(), "Cannot call function until connected. Call connect() first"
        sent, err = self._begin_action()
        if not err and instrument_id in self._code:
            inst = self._code[instrument_id]
            for side in (BID, ASK):
                for o in list(self._ours[inst][side]):
                    self._remove(o)
        self._log_action(sent, "delete_orders", instrument_id, None, None, None, None, None, err is None, err)
        return None

    def get_outstanding_orders(self, instrument_id):
        inst = self._code.get(instrument_id)
        out = {}
        if inst is None:
            return out
        for side in (BID, ASK):
            for o in self._ours[inst][side]:
                s = OrderStatus()
                s.order_id, s.instrument_id, s.price = o.order_id, instrument_id, from_ticks(o.tick)
                s.volume, s.side = o.volume, SIDE_NAMES[side]
                out[o.order_id] = s
        return out

    def sim_public_book_ns(self, instrument_id):
        return self._public_book_ns[self._code[instrument_id]]

    def get_last_price_book(self, instrument_id):
        """Historical book (minus liquidity we consumed) merged with our own resting orders."""
        inst = self._code.get(instrument_id)
        if inst is None:
            return None
        cached = self._pb_cache[inst]
        if cached is not None and cached[0] == self.book.version[inst]:
            return cached[1]   # like the live client: the same object until the book changes
        sides = []
        for side in (BID, ASK):
            lv = dict(self.book.depth(inst, side))
            for o in self._ours[inst][side]:
                lv[o.tick] = lv.get(o.tick, 0) + o.volume
            ticks = sorted(lv, reverse=(side == BID))
            sides.append([PriceVolume(from_ticks(t), lv[t]) for t in ticks])
        pb = PriceBook(timestamp=_dt(self._now), instrument_id=instrument_id, bids=sides[0], asks=sides[1])
        self._pb_cache[inst] = (self.book.version[inst], pb)
        return pb

    def get_instruments(self):
        return dict(self.defs)

    def get_tradable_instruments(self):
        return dict(self.defs)

    def get_positions(self):
        return {name: self._pos[i] for i, name in enumerate(self.instruments)}

    def get_positions_and_cash(self):
        return {name: {"volume": self._pos[i], "cash": self._cash[i]} for i, name in enumerate(self.instruments)}

    def get_cash(self) -> float:
        return sum(self._cash)

    def get_pnl(self, valuations=None):
        """Like optibook: cash + position valued at 'valuations', else at the last traded price."""
        valuations = valuations or {}
        pnl = 0.0
        for i, name in enumerate(self.instruments):
            pos = self._pos[i]
            if pos == 0:
                pnl += self._cash[i]
                continue
            if name in valuations:
                v = valuations[name]
            elif self._ltp[i] is not None:
                v = from_ticks(self._ltp[i])
            else:
                return None
            pnl += self._cash[i] + pos * v
        return pnl

    def poll_new_trades(self, instrument_id):
        inst = self._code.get(instrument_id)
        if inst is None:
            return []
        h = self._trade_hist[inst]
        k = min(self._trade_cnt[inst] - self._trade_polled[inst], len(h))
        self._trade_polled[inst] = self._trade_cnt[inst]
        return list(h)[len(h) - k:]

    def get_trade_history(self, instrument_id):
        inst = self._code.get(instrument_id)
        return [] if inst is None else list(self._trade_hist[inst])

    def _to_tick_obj(self, inst, rec):
        ts, tick, vol, aggr, tid = rec
        return TradeTick(timestamp=_dt(ts), instrument_id=self.instruments[inst], price=from_ticks(tick),
                         volume=vol, aggressor_side=SIDE_NAMES[aggr], buyer="", seller="", trade_id=tid)

    def poll_new_trade_ticks(self, instrument_id):
        inst = self._code.get(instrument_id)
        if inst is None:
            return []
        h = self._tick_hist[inst]
        k = min(self._tick_cnt[inst] - self._tick_polled[inst], len(h))
        self._tick_polled[inst] = self._tick_cnt[inst]
        return [self._to_tick_obj(inst, r) for r in list(h)[len(h) - k:]]

    def get_trade_tick_history(self, instrument_id):
        inst = self._code.get(instrument_id)
        return [] if inst is None else [self._to_tick_obj(inst, r) for r in self._tick_hist[inst]]

    # =====================================================================================
    # Sim-only helpers (not part of the optibook API; for the driver, logging and tests)
    # =====================================================================================
    def _mid(self, inst):
        b, a = self.book.best(inst, BID), self.book.best(inst, ASK)
        if b and a:
            self._last_mid[inst] = (b[0] + a[0]) / 200.0
        elif b or a:
            self._last_mid[inst] = from_ticks((b or a)[0])
        return self._last_mid[inst]

    def sim_time_ns(self) -> int:
        return self._now

    def sim_queue_position(self, order_id):
        """(number of historical orders ahead, volume ahead) for one of our resting orders, or None."""
        o = self._by_id.get(order_id)
        if o is None:
            return None
        vol = self._ahead_volume(o)
        return len(o.ahead), vol

    def sim_pnl(self):
        """(pnl marked at market mid, pnl marked at last traded price; NaN if no trade yet)."""
        mid_pnl, ltp_pnl = 0.0, 0.0
        for i in range(len(self.instruments)):
            pos, cash = self._pos[i], self._cash[i]
            mid = self._mid(i)
            mid_pnl += cash + (pos * mid if pos else 0.0)
            if pos:
                ltp_pnl += cash + pos * from_ticks(self._ltp[i]) if self._ltp[i] is not None else math.nan
            else:
                ltp_pnl += cash
        return mid_pnl, ltp_pnl

    def sim_tick_rows(self):
        """One row per instrument describing market and our state now (for the per-tick log)."""
        rows = []
        for i, name in enumerate(self.instruments):
            b, a = self.book.best(i, BID), self.book.best(i, ASK)
            ob, oa = self._ours[i][BID], self._ours[i][ASK]
            our_b = (from_ticks(ob[0].tick), sum(o.volume for o in ob if o.tick == ob[0].tick)) if ob else (None, 0)
            our_a = (from_ticks(oa[0].tick), sum(o.volume for o in oa if o.tick == oa[0].tick)) if oa else (None, 0)
            rows.append((self._now, name, self._pos[i], self._cash[i],
                         from_ticks(b[0]) if b else None, b[1] if b else 0,
                         from_ticks(a[0]) if a else None, a[1] if a else 0,
                         our_b[0], our_b[1], our_a[0], our_a[1], len(ob) + len(oa),
                         self._open_volume(i, BID), self._open_volume(i, ASK)))
        return rows

    TICK_COLUMNS = ["timestamp_ns", "instrument_id", "position", "cash", "best_bid", "best_bid_volume",
                    "best_ask", "best_ask_volume", "our_best_bid", "our_best_bid_volume", "our_best_ask",
                    "our_best_ask_volume", "our_open_orders", "our_open_bid_volume", "our_open_ask_volume"]
