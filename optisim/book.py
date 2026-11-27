"""Historical limit order book, rebuilt from limit-order rows only (IOC rows never rest).

Prices are integer ticks. Each side keeps a sorted list of price *keys* where key = -tick for bids
and +tick for asks, so on both sides a smaller key is a better price and index 0 is the best level.

Each historical order also carries a 'consumed' counter: liquidity our own aggressive orders took
from it. Its effective volume is max(0, remaining - consumed); level totals are effective volumes.
"""
from bisect import bisect_left, insort

from .data import BID


class Level:
    __slots__ = ("total", "orders")

    def __init__(self):
        self.total = 0          # effective volume at this level
        self.orders = {}        # order_id -> None, insertion order == time priority


class Book:
    def __init__(self, n_instruments):
        self.levels = [[{}, {}] for _ in range(n_instruments)]   # [inst][side] key -> Level
        self.keys = [[[], []] for _ in range(n_instruments)]     # [inst][side] sorted keys
        self.orders = {}  # order_id -> [inst, side, key, remaining, consumed]
        self.version = [0] * n_instruments   # bumped on every change, for caching derived views

    # ---- updates from the historical feed ----
    def add(self, oid, inst, side, tick, vol):
        key = -tick if side == BID else tick
        lv_map = self.levels[inst][side]
        lv = lv_map.get(key)
        if lv is None:
            lv = lv_map[key] = Level()
            insort(self.keys[inst][side], key)
        lv.orders[oid] = None
        lv.total += vol
        self.orders[oid] = [inst, side, key, vol, 0]
        self.version[inst] += 1

    def update(self, oid, vol):
        """Set remaining volume of a resting order (0 removes it)."""
        o = self.orders.get(oid)
        if o is None:
            return
        inst, side, key, rem, cons = o
        self.version[inst] += 1
        lv = self.levels[inst][side][key]
        old_eff = rem - cons if rem > cons else 0
        new_eff = vol - cons if vol > cons else 0
        lv.total += new_eff - old_eff
        if vol <= 0:
            del self.orders[oid]
            del lv.orders[oid]
            if not lv.orders:
                del self.levels[inst][side][key]
                ks = self.keys[inst][side]
                del ks[bisect_left(ks, key)]
        else:
            o[3] = vol

    # ---- our liquidity taking ----
    def effective(self, oid):
        o = self.orders.get(oid)
        if o is None:
            return 0
        return o[3] - o[4] if o[3] > o[4] else 0

    def consume(self, oid, n):
        o = self.orders.get(oid)
        if o is None or n <= 0:
            return
        old_eff = o[3] - o[4] if o[3] > o[4] else 0
        o[4] += n
        self.version[o[0]] += 1
        new_eff = o[3] - o[4] if o[3] > o[4] else 0
        self.levels[o[0]][o[1]][o[2]].total += new_eff - old_eff

    # ---- queries ----
    def best(self, inst, side):
        """(tick, effective volume) of the best non-empty level, or None."""
        lv_map = self.levels[inst][side]
        for key in self.keys[inst][side]:
            tot = lv_map[key].total
            if tot > 0:
                return (-key if side == BID else key), tot
        return None

    def depth(self, inst, side):
        """[(tick, effective volume)] best first, empty levels skipped."""
        lv_map = self.levels[inst][side]
        out = []
        for key in self.keys[inst][side]:
            tot = lv_map[key].total
            if tot > 0:
                out.append(((-key if side == BID else key), tot))
        return out

    def volume_better_than(self, inst, side, key):
        """Effective volume on 'side' at prices strictly better than 'key'."""
        ks = self.keys[inst][side]
        lv_map = self.levels[inst][side]
        tot = 0
        for k in ks[:bisect_left(ks, key)]:
            tot += lv_map[k].total
        return tot

    def order_ids_at(self, inst, side, key):
        lv = self.levels[inst][side].get(key)
        return list(lv.orders) if lv else []

    def raw_depth(self, inst, side):
        """[(tick, remaining volume)] ignoring 'consumed' -- the pure historical book."""
        lv_map = self.levels[inst][side]
        out = []
        for key in self.keys[inst][side]:
            out.append(((-key if side == BID else key), sum(self.orders[o][3] for o in lv_map[key].orders)))
        return out
