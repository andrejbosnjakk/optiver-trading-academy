"""Passive market making in each dual, hedged in the original.

  fair = mid of X
  bid  = min(fair - min_edge - skew * pos_dual, dual_best_bid + 0.01)   rounded down to the tick
  ask  = max(fair + min_edge - skew * pos_dual, dual_best_ask - 0.01)   rounded up to the tick
dual_best_bid/ask are the other participants' best prices (our own quote is taken out of the
book). A quote is also kept one tick away from the other side, so it never trades on arrival,
and never crosses fair: bid <= fair - fair_margin, ask >= fair + fair_margin. So skew can move both
quotes freely (slowing down buying when long) without ever forcing a sale below fair.

size = quote_size, capped so the worst case (position + this quote) stays within the limit, in the
dual and in X (where the hedge will go); capacity is re-checked from fresh positions right
before each insert/amend, because fills can land while earlier calls of the same tick block. A quote is only replaced when its target price changes;
if only the size differs, the volume is amended (keeps queue priority).

Every tick, new dual fills (poll_new_trades) are hedged with an IOC in X at X's best price made
worse by hedge_slack. On ticks without a hedge, any leftover pair imbalance (pos X + pos X_DUAL)
is closed the same way. Quoting is throttled (14 of 20 actions/s, the guard's cap), keeping room for
hedges; if a quote must move but there is only budget for one action, it is just deleted.

Standalone file (no optisim imports) so it runs unchanged in the sim and live.
"""
import math
import time
from collections import deque


def now_ns(exchange):
    return exchange.sim_time_ns() if hasattr(exchange, "sim_time_ns") else time.time_ns()


class DualMM:
    def __init__(self, pairs=(("ASML", "ASML_DUAL"), ("SAP", "SAP_DUAL")), min_edge=0.04, skew=0.001,
                 quote_size=5, hedge_slack=0.02, fair_margin=0.01, position_limit=100,
                 max_quote_actions_per_s=14, max_actions_per_s=20):
        self.pairs = pairs
        self.min_edge = min_edge
        self.skew = skew
        self.quote_size = quote_size
        self.slack = hedge_slack
        self.margin = fair_margin
        self.limit = position_limit
        self.quote_budget = max_quote_actions_per_s
        self.total_budget = max_actions_per_s
        self._actions = deque()

    # ---- helpers ----
    def _used(self, exchange):
        now = now_ns(exchange)
        while self._actions and self._actions[0] <= now - 1_000_000_000:
            self._actions.popleft()
        return len(self._actions)

    def _act(self, exchange):
        self._actions.append(now_ns(exchange))

    def _quote_capacity(self, exchange, orig, dual, side):
        """Largest quote on 'side' of the dual that keeps the worst case within the limit (no other
        open orders on that side are assumed: we hold at most one per side and replace it)."""
        positions = exchange.get_positions()
        pos_d, pos_o = positions.get(dual, 0), positions.get(orig, 0)
        if side == "bid":
            return min(self.quote_size, self.limit - pos_d, self.limit + pos_o)
        return min(self.quote_size, self.limit + pos_d, self.limit - pos_o)

    def _hedge(self, exchange, orig, side, volume):
        """IOC in the original; side 'bid' buys. Capped by worst-case capacity."""
        positions = exchange.get_positions()
        pos = positions.get(orig, 0)
        open_vol = sum(o.volume for o in exchange.get_outstanding_orders(orig).values() if o.side == side)
        cap = self.limit - pos - open_vol if side == "bid" else self.limit + pos - open_vol
        volume = min(volume, cap)
        book = exchange.get_last_price_book(orig)
        if volume <= 0 or book is None or self._used(exchange) + 1 > self.total_budget:
            return False
        lv = book.asks if side == "bid" else book.bids
        if not lv:
            return False
        px = lv[0].price + self.slack if side == "bid" else lv[0].price - self.slack
        self._act(exchange)
        exchange.insert_order(orig, price=round(px, 2), volume=volume, side=side, order_type="ioc")
        return True

    # ---- logic ----
    def on_tick(self, exchange):
        for orig, dual in self.pairs:
            net = sum(t.volume if t.side == "bid" else -t.volume for t in exchange.poll_new_trades(dual))
            hedged = net != 0 and self._hedge(exchange, orig, "ask" if net > 0 else "bid", abs(net))
            if not hedged:
                positions = exchange.get_positions()
                imb = positions.get(orig, 0) + positions.get(dual, 0)
                if imb != 0:
                    self._hedge(exchange, orig, "ask" if imb > 0 else "bid", abs(imb))
            self._quote(exchange, orig, dual)

    def _quote(self, exchange, orig, dual):
        bo, bd = exchange.get_last_price_book(orig), exchange.get_last_price_book(dual)
        if bo is None or bd is None or not bo.bids or not bo.asks:
            return
        fair = (bo.bids[0].price + bo.asks[0].price) / 2
        mine = exchange.get_outstanding_orders(dual)
        own = {}
        for o in mine.values():
            own[(o.side, o.price)] = own.get((o.side, o.price), 0) + o.volume
        other_bids = [lv.price for lv in bd.bids if lv.volume > own.get(("bid", lv.price), 0)]
        other_asks = [lv.price for lv in bd.asks if lv.volume > own.get(("ask", lv.price), 0)]

        pos_d = exchange.get_positions().get(dual, 0)
        shift = self.skew * pos_d
        bid = fair - self.min_edge - shift
        ask = fair + self.min_edge - shift
        if other_bids:
            bid = min(bid, other_bids[0] + 0.01)
        if other_asks:
            bid = min(bid, other_asks[0] - 0.01)
            ask = max(ask, other_asks[0] - 0.01)
        if other_bids:
            ask = max(ask, other_bids[0] + 0.01)
        bid = min(bid, fair - self.margin)   # never cross fair
        ask = max(ask, fair + self.margin)
        targets = {
            "bid": (math.floor(bid * 100 + 1e-6), self._quote_capacity(exchange, orig, dual, "bid")),
            "ask": (math.ceil(ask * 100 - 1e-6), self._quote_capacity(exchange, orig, dual, "ask")),
        }
        for side, (tick, size) in targets.items():
            current = [o for o in mine.values() if o.side == side]
            for extra in current[1:]:          # we keep at most one quote per side
                if self._used(exchange) + 1 > self.total_budget:
                    break
                self._act(exchange)
                exchange.delete_order(dual, order_id=extra.order_id)
            cur = current[0] if current else None
            used = self._used(exchange)
            if size <= 0:
                if cur and used + 1 <= self.total_budget:
                    self._act(exchange)
                    exchange.delete_order(dual, order_id=cur.order_id)
                continue
            if cur is not None and round(cur.price * 100) == tick:
                if cur.volume != size and used + 1 <= self.quote_budget:
                    size = self._quote_capacity(exchange, orig, dual, side)  # fresh: fills may have landed
                    if size > cur.volume:
                        # amend sets the remaining volume; if the order partly fills while the amend is
                        # in flight, fill + new volume lands on top of the position. Assume it all fills.
                        size = max(cur.volume, size - cur.volume)
                    if 0 < size != cur.volume:
                        self._act(exchange)
                        exchange.amend_order(dual, order_id=cur.order_id, volume=size)
                continue
            if cur is not None:
                if used + 2 > self.quote_budget:
                    if used + 1 <= self.total_budget:   # can't move it: at least don't leave it stale
                        self._act(exchange)
                        exchange.delete_order(dual, order_id=cur.order_id)
                    continue
                self._act(exchange)
                exchange.delete_order(dual, order_id=cur.order_id)
            elif used + 1 > self.quote_budget:
                continue
            size = self._quote_capacity(exchange, orig, dual, side)  # fresh: fills may have landed
            if size <= 0:
                continue
            self._act(exchange)
            exchange.insert_order(dual, price=tick / 100, volume=size, side=side, order_type="limit")
