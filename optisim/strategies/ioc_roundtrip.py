"""Test strategy: buy 1 lot of ASML by IOC every 10s, sell it again by IOC 5s later.

Standalone file (no optisim imports) so it runs unchanged in the sim and live.
"""
import time


def now_ns(exchange):
    # the sim exposes its simulated clock; live we use the wall clock
    return exchange.sim_time_ns() if hasattr(exchange, "sim_time_ns") else time.time_ns()


class IocRoundTrip:
    def __init__(self, instrument="ASML", period_s=10, hold_s=5):
        self.instrument = instrument
        self.period_ns = int(period_s * 1e9)
        self.hold_ns = int(hold_s * 1e9)
        self.next_buy = None
        self.sell_at = None
        self.log = []  # (decision time ns, side, limit price, response)

    def on_tick(self, exchange):
        now = now_ns(exchange)
        if self.next_buy is None:
            self.next_buy = now
        position = exchange.get_positions().get(self.instrument, 0)
        book = exchange.get_last_price_book(self.instrument)
        if book is None:
            return
        if position > 0 and self.sell_at is not None and now >= self.sell_at and book.bids:
            price = book.bids[0].price
            r = exchange.insert_order(self.instrument, price=price, volume=position, side="ask", order_type="ioc")
            self.log.append((now, "ask", price, r))
        elif position == 0 and now >= self.next_buy and book.asks:
            price = book.asks[0].price
            r = exchange.insert_order(self.instrument, price=price, volume=1, side="bid", order_type="ioc")
            self.log.append((now, "bid", price, r))
            self.next_buy += self.period_ns * ((now - self.next_buy) // self.period_ns + 1)
            self.sell_at = now + self.hold_ns
