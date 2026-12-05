"""Price change limit: the guard refuses inserts priced too far from the mid; flatten clamps its price.

Run:  python -m optisim.tests.test_price_limit
"""
from types import SimpleNamespace as NS

from optisim.live.flatten import close_price
from optisim.live.guard import price_limit_error


def book(bid, ask):
    return NS(bids=[NS(price=bid, volume=10)] if bid else [], asks=[NS(price=ask, volume=10)] if ask else [])


def main():
    fut = NS(tick_size=0.1, price_change_limit=NS(absolute_change=5.0, relative_change=0.1))
    etf = NS(tick_size=0.1, price_change_limit=NS(absolute_change=5.0, relative_change=0.1))
    # 190 future: allowed 0.9 * min(5, 19) = 4.5 from mid
    assert price_limit_error(book(189.9, 190.1), fut, 190.15) is None            # a normal hedge
    assert price_limit_error(book(189.9, 190.1), fut, 194.4) is None
    assert price_limit_error(book(189.9, 190.1), fut, 194.6) is not None
    assert price_limit_error(book(189.9, 190.1), fut, 185.4) is not None
    # 30 stock: relative binds, 0.9 * 3.0 = 2.7
    assert price_limit_error(book(29.99, 30.01), etf, 32.6) is None
    assert price_limit_error(book(29.99, 30.01), etf, 32.8) is not None
    # one-sided book: that side is the reference; no book: refused
    assert price_limit_error(book(None, 50.0), etf, 54.4) is None
    assert price_limit_error(book(None, 50.0), etf, 54.6) is not None
    assert price_limit_error(book(None, None), etf, 50.0) is not None
    assert price_limit_error(None, None, 50.0) is not None                        # defaults 5.0 / 10%
    # flatten: slack clamped to 90% of the limit, on the tick grid, rounded back towards the level
    assert close_price(190.3, "ask", 0.05, fut) == 190.3
    assert close_price(190.3, "bid", 0.15, fut) == 190.4
    assert close_price(190.3, "ask", 50.0, fut) == 185.8                          # 190.3 - 4.5
    assert close_price(30.00, "bid", 10.0, NS(tick_size=0.01, price_change_limit=None)) == 32.7
    print("PASS")


if __name__ == "__main__":
    main()
