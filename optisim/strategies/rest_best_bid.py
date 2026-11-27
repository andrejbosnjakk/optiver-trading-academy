"""Test strategy: keep 1 lot resting at the best bid of ASML_DUAL (re-join when the best bid moves),
until max_position lots have been bought.

Standalone file (no optisim imports) so it runs unchanged in the sim and live.
"""


class RestBestBid:
    def __init__(self, instrument="ASML_DUAL", max_position=3):
        self.instrument = instrument
        self.max_position = max_position
        self.order_ids = []  # every order we inserted

    def on_tick(self, exchange):
        inst = self.instrument
        orders = exchange.get_outstanding_orders(inst)
        if exchange.get_positions().get(inst, 0) >= self.max_position:
            if orders:
                exchange.delete_orders(inst)
            return
        book = exchange.get_last_price_book(inst)
        if book is None:
            return
        # best bid of the other participants: the book includes our own orders, so take them out
        own = {}
        for o in orders.values():
            if o.side == "bid":
                own[o.price] = own.get(o.price, 0) + o.volume
        others = [lv.price for lv in book.bids if lv.volume > own.get(lv.price, 0)]
        if not others:
            return
        best_bid = others[0]
        for oid, o in orders.items():
            if o.price == best_bid:
                return  # still at the best bid: keep our queue position
            exchange.delete_order(inst, order_id=oid)
        r = exchange.insert_order(inst, price=best_bid, volume=1, side="bid", order_type="limit")
        if r.success:
            self.order_ids.append(r.order_id)
