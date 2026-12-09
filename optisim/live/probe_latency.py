"""Quick live checks for the latency / data ideas. Run in the course terminal, with NO other strategy running
on the team account (the 'rtt' test logs in).

  python -u probe_latency.py feed      # 25 s, read-only: does the server allow the order-level feed (with usernames)?
  python -u probe_latency.py handoff   # 40 s, read-only: thread hand-off delay at the default vs a short GIL switch interval
  python -u probe_latency.py race      # 30 s, read-only: does a 625 order event arrive before the price book shows it?
  python -u probe_latency.py rtt       # ~40 s, logs in: order round trip, normal client vs sent from inside the network loop
                                         (inserts 1-lot MU bids 5% below the market and deletes them; nothing fills)
"""
import asyncio, sys, threading, time, statistics
from collections import Counter

from optibook.exchange_client import InfoClient


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def summary(name, us):
    print(f"  {name:<34} n={len(us):5d}  p50 {pct(us, .5):8.0f} us  p90 {pct(us, .9):8.0f} us  p99 {pct(us, .99):8.0f} us", flush=True)


# ---------------------------------------------------------------- 1. order-level feed (read-only)
async def feed_test(seconds=25):
    types = Counter()
    ic = InfoClient(book_update_type=["price", "order"])
    ic.add_message_callback(lambda m: types.__setitem__(m.type, types[m.type] + 1))
    try:
        await ic.connect()
    except Exception as e:
        print("SUBSCRIPTION REFUSED / FAILED:", repr(e))
        return
    print("connected; listening", seconds, "s ...", flush=True)
    await asyncio.sleep(seconds)
    total = sum(len(d) for d in ic._order_history.values())
    print("\nmessages by type:", dict(types))
    print("order-level events stored:", total)
    if total:
        users, vols = Counter(), Counter()
        for inst, d in ic._order_history.items():
            for o in d:
                users[o.username] += 1
                vols[(inst, o.volume)] += 1
        print("YES: order-level feed is available.")
        print("usernames seen (top 15):", users.most_common(15))
        print("625-lot orders seen:", sum(v for (i, vol), v in vols.items() if vol == 625))
        sample = next(iter(ic._order_history.values()))
        print("sample events:", list(sample)[-3:])
    else:
        print("NO order-level events arrived (feed not available to this account, or empty).")
    await ic.disconnect()


# ---------------------------------------------------------------- 2. thread hand-off delay (read-only)
def handoff_test(seconds=20):
    evt, last = threading.Event(), [0]
    loop = asyncio.new_event_loop()
    ic = InfoClient()

    def on_msg(_m):
        last[0] = time.perf_counter_ns()
        evt.set()

    ic.add_message_callback(on_msg)

    def run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(ic.connect())
        loop.run_forever()

    threading.Thread(target=run, daemon=True).start()
    time.sleep(3)
    for interval in (0.005, 0.0002):
        sys.setswitchinterval(interval)
        delays, end = [], time.time() + seconds
        while time.time() < end:
            if evt.wait(1.0):
                now = time.perf_counter_ns()
                evt.clear()
                delays.append((now - last[0]) / 1e3)
        summary(f"switchinterval {interval * 1e3:.1f} ms", delays)
    sys.setswitchinterval(0.005)


# ---------------------------------------------------------------- 3. order round trip (logs in, harmless orders)
def rtt_test(n=10):
    from optibook.synchronous_client import Exchange
    e = Exchange()
    e.connect()
    time.sleep(2)
    book = e.get_last_price_book("MU")
    if not book or not book.bids:
        print("no MU book yet; try again"); return
    px = round(book.bids[0].price * 0.95, 2)
    print(f"using 1-lot MU bids at {px} (best bid {book.bids[0].price}); each is deleted right after", flush=True)
    loop = e._wrapper.get_loop()

    def sync_once():
        t0 = time.perf_counter_ns()
        r = e.insert_order("MU", price=px, volume=1, side="bid", order_type="limit")
        t1 = time.perf_counter_ns()
        if r.success:
            e.delete_order("MU", order_id=r.order_id)
        return (t1 - t0) / 1e3

    async def inloop_once():
        t0 = time.perf_counter_ns()
        r = await e._e.insert_order(instrument_id="MU", price=px, volume=1, side="bid", order_type="limit")
        t1 = time.perf_counter_ns()
        if r.success:
            await e._e.delete_order("MU", r.order_id)
        return (t1 - t0) / 1e3

    try:
        for label, interval in (("normal client, switch 5 ms", 0.005), ("normal client, switch 0.2 ms", 0.0002)):
            sys.setswitchinterval(interval)
            xs = []
            for _ in range(n):
                xs.append(sync_once()); time.sleep(0.4)
            summary(label, xs)
        sys.setswitchinterval(0.005)
        xs = []
        for _ in range(n):
            xs.append(asyncio.run_coroutine_threadsafe(inloop_once(), loop).result()); time.sleep(0.4)
        summary("inside network loop (no hand-off)", xs)
    finally:
        for o in list(e.get_outstanding_orders("MU").values()):
            e.delete_order("MU", order_id=o.order_id)
        e.disconnect()


# ---------------------------------------------------------------- 4. order event vs price book: which arrives first (read-only)
async def race_test(seconds=30):
    from optibook.idl import info_capnp
    PB, OE = info_capnp.PriceBook.schema.node.id, info_capnp.OrderEvents.schema.node.id
    ic = InfoClient(book_update_type=["price", "order"])
    pending = {}            # order_id -> (instrument, side, price, arrival_ns, level_already_in_book)
    seen_order_len = {}
    first_book, book_first = [], 0

    def has_level(inst, side, price):
        b = ic._last_price_book_by_instrument_id.get(inst)
        if not b:
            return False
        lv = b.bids if side == "bid" else b.asks
        return any(abs(l.price - price) < 1e-9 for l in lv)

    def on_msg(m):
        nonlocal book_first
        now = time.perf_counter_ns()
        if m.type == OE:
            for inst, d in ic._order_history.items():
                n0 = seen_order_len.get(inst, 0)
                if len(d) < n0:
                    n0 = 0
                for o in list(d)[n0:]:
                    if o.action == "new" and o.volume == 625 and o.order_type == "limit":
                        already = has_level(inst, o.side, o.price)
                        book_first += already
                        pending[o.order_id] = (inst, o.side, o.price, now, already)
                seen_order_len[inst] = len(d)
        elif m.type == PB:
            done = []
            for oid, (inst, side, price, t0, already) in pending.items():
                if not already and has_level(inst, side, price):
                    first_book.append((now - t0) / 1e3)
                    done.append(oid)
                elif (now - t0) > 2e9:
                    done.append(oid)
            for oid in done:
                pending.pop(oid, None)

    ic.add_message_callback(on_msg)
    await ic.connect()
    print("listening", seconds, "s for 625-lot orders ...", flush=True)
    await asyncio.sleep(seconds)
    n = len(first_book) + book_first
    print(f"\n625 orders matched: {n}")
    print(f"  level already in the price book when the order event arrived: {book_first}")
    print(f"  order event first, price book showed the level later:        {len(first_book)}")
    if first_book:
        summary("order event -> price book delay", first_book)
    await ic.disconnect()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "feed"
    if mode == "feed":
        asyncio.run(feed_test())
    elif mode == "handoff":
        handoff_test()
    elif mode == "rtt":
        rtt_test()
    elif mode == "race":
        asyncio.run(race_test())
    else:
        print(__doc__)
