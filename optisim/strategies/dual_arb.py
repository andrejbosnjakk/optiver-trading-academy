"""Dual-listing arb with a sized hedge.

When X_DUAL's bid > X's ask + min_edge (or X's bid > X_DUAL's ask + min_edge):
  1. IOC the dual leg at the dual's best price, size = min(lots at both best levels, worst-case
     capacity on both legs, max_size);
  2. hedge exactly what filled with an IOC in X, at the X price seen at detection made worse by
     hedge_slack (so it still fills if X moved a little).
Every tick without a hedge, any leftover pair imbalance (pos X + pos X_DUAL != 0) is closed with
an IOC in X (also with hedge_slack). No passive quoting.

Standalone file (no optisim imports) so it runs unchanged in the sim and live. Live, a fill
notification can arrive just after the order response; anything a hedge misses that way is
picked up by the leftover check on the next tick.
"""
import time
from collections import deque


def now_ns(exchange):
    return exchange.sim_time_ns() if hasattr(exchange, "sim_time_ns") else time.time_ns()


class DualArb:
    def __init__(self, pairs=(("ASML", "ASML_DUAL"), ("SAP", "SAP_DUAL")), min_edge=0.05, max_size=50,
                 hedge_slack=0.02, position_limit=100, max_actions_per_s=20):
        self.pairs = pairs
        self.min_edge_ticks = round(min_edge * 100)
        self.max_size = max_size
        self.slack = hedge_slack
        self.limit = position_limit
        self.max_actions_per_s = max_actions_per_s   # exchange allows 25; keep headroom
        self._actions = deque()
        # one record per arb: (time ns, dual, dual side, size, dual filled, hedge order id, hedge volume)
        self.arbs = []

    # ---- helpers ----
    def _capacity(self, exchange, positions, instrument, side):
        open_vol = sum(o.volume for o in exchange.get_outstanding_orders(instrument).values() if o.side == side)
        pos = positions.get(instrument, 0)
        return self.limit - pos - open_vol if side == "bid" else self.limit + pos - open_vol

    def _rate_ok(self, exchange, n):
        now = now_ns(exchange)
        while self._actions and self._actions[0] <= now - 1_000_000_000:
            self._actions.popleft()
        return len(self._actions) + n <= self.max_actions_per_s

    def _ioc(self, exchange, instrument, side, price, volume):
        self._actions.append(now_ns(exchange))
        r = exchange.insert_order(instrument, price=round(price, 2), volume=volume, side=side, order_type="ioc")
        return r.order_id if r.success else None

    def _hedge_price(self, book, side):
        if side == "bid":
            return book.asks[0].price + self.slack if book.asks else None
        return book.bids[0].price - self.slack if book.bids else None

    # ---- logic ----
    def on_tick(self, exchange):
        for orig, dual in self.pairs:
            if not self._arb(exchange, orig, dual):
                self._close_imbalance(exchange, orig, dual)

    def _arb(self, exchange, orig, dual):
        bo, bd = exchange.get_last_price_book(orig), exchange.get_last_price_book(dual)
        if bo is None or bd is None:
            return False
        # (dual side we trade, dual level we hit, orig side of the hedge, orig level)
        for dual_side, dual_lv, hedge_side, orig_lv in (("ask", bd.bids, "bid", bo.asks),
                                                        ("bid", bd.asks, "ask", bo.bids)):
            if not dual_lv or not orig_lv:
                continue
            edge = round((dual_lv[0].price - orig_lv[0].price) * 100) * (1 if dual_side == "ask" else -1)
            if edge <= self.min_edge_ticks:
                continue
            positions = exchange.get_positions()
            size = min(dual_lv[0].volume, orig_lv[0].volume, self.max_size,
                       self._capacity(exchange, positions, dual, dual_side),
                       self._capacity(exchange, positions, orig, hedge_side))
            if size <= 0 or not self._rate_ok(exchange, 2):
                continue
            t = now_ns(exchange)
            oid = self._ioc(exchange, dual, dual_side, dual_lv[0].price, size)
            filled = sum(tr.volume for tr in exchange.poll_new_trades(dual) if tr.order_id == oid)
            hedge_id = None
            if filled > 0:
                px = orig_lv[0].price + self.slack if hedge_side == "bid" else orig_lv[0].price - self.slack
                hedge_id = self._ioc(exchange, orig, hedge_side, px, filled)
            self.arbs.append((t, dual, dual_side, size, filled, hedge_id, filled))
            return filled > 0
        return False

    def _close_imbalance(self, exchange, orig, dual):
        positions = exchange.get_positions()
        imb = positions.get(orig, 0) + positions.get(dual, 0)
        if imb == 0:
            return
        side = "ask" if imb > 0 else "bid"
        vol = min(abs(imb), self._capacity(exchange, positions, orig, side))
        book = exchange.get_last_price_book(orig)
        px = self._hedge_price(book, side) if book else None
        if vol > 0 and px is not None and self._rate_ok(exchange, 1):
            self._ioc(exchange, orig, side, px, vol)
