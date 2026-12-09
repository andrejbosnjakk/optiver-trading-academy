"""Safety wrapper around any strategy: rate limit, worst-case position cap, kill switch, CSV logs.

    guard = Guard(DualMM(position_limit=30), max_pos=30, max_loss=500, log_dir="logs")
    guard.on_tick(exchange)   # call this instead of strategy.on_tick, live or in the sim

The strategy receives a SafeExchange: the normal Exchange API, except that order actions are
refused locally (success=False, nothing sent) when they would
  - exceed max_actions_per_s order actions in the last second (all instruments together), or more than
    BURST_FRAC of that in the last BURST_MS (spreads a batch over the second: the exchange counts by
    arrival, and a stalled batch arriving at once disconnected us at 23/s on 4 Dec), or
  - push the worst case (position + all open orders on that side + new volume) past +-max_pos, or
  - (inserts) put the limit price further from the current mid than PRICE_LIMIT_MARGIN times the
    instrument's price change limit, min(absolute, relative * mid) (5.0 / 10% on the competition
    exchange); no book -> refused, the distance can't be checked, or
  - (inserts) cross one of our own resting or in-flight orders on the other side (the exchange rejects
    a self-trade and may drop the connection).
Remote calls (optibook client source): insert / amend / delete / delete_orders, and login + book
subscriptions on every (re)connect; all counted here. get_positions, get_pnl, get_outstanding_orders,
get_last_price_book, poll_new_trades, get_instruments and the social feed read local state (no request).
A call that fails because we are disconnected is refused the same way instead of raising.

Kill switch: when pnl (marked at mid; with loss_avg_s > 0 its average over the last loss_avg_s seconds,
peak included, so a jump in one mid cannot trigger it) falls more than max_loss below its peak, when the
realised pnl since the guard started (max_realised_loss; average cost per instrument over our own fills, a
position held at start costed at its mid then; mid moves on open positions do not count) is below
-max_realised_loss, when we
have been disconnected max_disconnects times, when the strategy raises, or when duration_s has passed, the
guard stops calling the strategy, deletes all orders (no flattening: positions stay, valued at mid) and
sets .stopped. The deletes obey the same rate limit, so they may take a few loops; it gives up after
shutdown_timeout_s.

Speed (live): the runner wakes the guard on every info-feed message (EventFeed), and the strategy can
send several order actions at once without waiting for each reply (SafeExchange.batch(): the coroutines
go straight to optibook's asyncio loop, replies are collected at flush, ~1 round trip per batch).
Fill logging and the pnl check run after the strategy, throttled to every check_every_ms.

Logs (CSV, flushed on every line so they can be downloaded mid-run), in log_dir:
  actions.csv  every order action incl. refusals, with the wall-clock duration of the call and the
               reaction time: react_us = our send time - local receive time of the triggering
               message; exch_to_send_us = our send time - the exchange's timestamp of that message
               (includes the feed's network delay and any clock offset)
  fills.csv    every own trade (from get_trade_history, deduplicated by trade_id)
  pnl.csv      pnl at mid and at last traded price, cash and positions, every pnl_every_s
  events.csv   connects, disconnects, kill switch
  rate.csv     per second with any action: requests sent (incl. reconnects), refused by the local rate
               limit, the budget, and the requests per instrument
  limits.csv   every exchange risk-limit notification (optibook logs them: "Notification [limit-checker]"): one row
               per breached limit with its value, and all our positions at that moment (json). The exchange
               force-reduces positions to 90% of the limit at 2% worse than fair on every breach.
  social.csv   every social media post (poll_new_social_media_feeds): recv_ns = when we polled it (at most
               check_every_ms after arrival), exch_ns = the exchange's timestamp, full post and meta_data.
               Passive: nothing trades on it.

Standalone file (no optisim imports): copy it next to live_runner.py in the cloud.
"""
import asyncio
import csv
import json
import logging
import math
import re
import os
import sys
import threading
import time
import traceback
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone


def _clock(exchange):
    return exchange.sim_time_ns() if hasattr(exchange, "sim_time_ns") else time.time_ns()


def _utc(ns):
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


class Refused:
    """Stands in for Insert/Amend/DeleteOrderResponse when the guard does not send an action."""

    def __init__(self, reason):
        self.success, self.order_id, self.error_reason = False, None, reason

    def __repr__(self):
        return f"Refused({self.error_reason!r})"


class _Csv:
    def __init__(self, path, header):
        new = not os.path.exists(path)
        self._f = open(path, "a", newline="", buffering=1)
        self._w = csv.writer(self._f)
        self._lock = threading.Lock()       # events.csv is also written from optibook's network thread
        if new:
            self._w.writerow(header)

    def write(self, row):
        with self._lock:
            self._w.writerow(row)
            self._f.flush()

    def close(self):
        self._f.close()


class EventFeed:
    """Wakes the main loop on every info-feed message (books, order events, trade ticks), via optibook's
    InfoClient.add_message_callback; the callback runs on optibook's network thread and only stores
    (exchange timestamp, local receive time) and sets an Event."""

    def __init__(self):
        self.evt = threading.Event()
        self.last = (None, None)     # (exchange ts ns, local receive ns) of the latest message
        self.count = 0
        self.attached_ns = None      # feed-stall clock starts here when no message has arrived yet
        self.recv = {}               # exchange ts (us) -> local receive ns, recent messages (ioc_latency.csv)

    def attach(self, exchange):
        info = getattr(exchange, "_i", None)
        if info is None or not hasattr(info, "add_message_callback"):
            return False
        info.add_message_callback(self._on_msg)
        for c in (info, getattr(exchange, "_e", None)):
            if c is not None and hasattr(c, "add_disconnect_callback"):
                c.add_disconnect_callback(lambda *a, **k: self.evt.set())
        self.attached_ns = time.time_ns()
        return True

    def silent_ns(self, now):
        """Nanoseconds since the last message (or since attaching, before the first one)."""
        last = self.last[1]
        if last is None or (self.attached_ns is not None and last < self.attached_ns):
            last = self.attached_ns
        return 0 if last is None else now - last

    def _on_msg(self, msg):
        self.last = (msg.timestamp, time.time_ns())
        if len(self.recv) > 50_000:
            self.recv = {}
        self.recv[msg.timestamp // 1000] = self.last[1]
        self.count += 1
        self.evt.set()

    def wait(self, timeout):
        """Block until a message arrives (or timeout). Returns the trigger (exchange ts, receive ns);
        (None, now) on a timeout. Clearing before the caller reads the state means a message arriving
        while we work wakes the next wait at once (updates coalesce; nothing is missed)."""
        got = self.evt.wait(timeout)
        self.evt.clear()
        return self.last if got else (None, time.time_ns())


FAST_STALE_NS = 500_000_000            # the fast path acts only on a snapshot younger than this


class FastPath:
    """625 / futures-bot pickoff on optibook's network thread (live, --fast-path).

    InfoClient.onOrder is wrapped: right after a "new" limit order is stored, if its volume is a bot size for
    that instrument and its price is through the engine's published limit (fair -+ X), an IOC goes out at once
    (a task on the same asyncio loop) for min(volume, room). The engine (its own thread) publishes per pass:
    {instrument: (bot sizes, buy-at-or-below, sell-at-or-above, room bid, room ask, fair, X, module)} and the
    send seq its rooms already count; the fast path subtracts its own later sends, and the engine's inserts in
    between (consume). Rate: SafeExchange.take_slot, shared with the engine. One IOC per bot order id. The
    engine drains replied IOCs (drain) into its usual bookkeeping and logs."""

    def __init__(self, safe):
        self.safe = safe
        self.lock = threading.Lock()
        self.pub = ({}, 0, 0)            # (snapshot, seq it counts, publish ns); replaced whole, never mutated
        self.rooms = {}                  # (inst, side) -> lots consumed by engine inserts since the publish
        self.seq = 0
        self.recs = deque()              # sent, not yet drained (in send order)
        self.sent_oids = {}              # bot order id -> ns
        self.skips = Counter()
        self.error = None
        self.loop = self.e = None

    def attach(self, exchange):
        info, e, w = getattr(exchange, "_i", None), getattr(exchange, "_e", None), getattr(exchange, "_wrapper", None)
        if info is None or e is None or w is None or not hasattr(type(info), "onOrder"):
            return False
        self.e, self.loop = e, w.get_loop()
        original = type(info).onOrder.__get__(info)
        history = info._order_history

        def on_order(msg, timestamp):
            original(msg, timestamp)
            if self.error is None:
                try:
                    self._on_order(history[msg.instrumentId][-1])
                except Exception as exc:      # never break the client's read loop
                    self.error = repr(exc)
        info.onOrder = on_order
        return True

    def publish(self, snap, seq):
        with self.lock:
            self.pub = (snap, seq, time.time_ns())
            self.rooms = {}

    def consume(self, inst, side, volume):
        """An engine insert after the publish: it uses the same room."""
        if inst in self.pub[0]:
            with self.lock:
                self.rooms[inst, side] = self.rooms.get((inst, side), 0) + volume

    def inflight_upto(self):
        """(current seq, {(inst, side): lots of sent IOCs not yet drained})."""
        with self.lock:
            out = defaultdict(int)
            for r in self.recs:
                out[r["inst"], r["side"]] += r["size"]
            return self.seq, out

    def _on_order(self, o):
        if o.action != "new" or o.order_type != "limit":
            return
        snap, pub_seq, pub_ns = self.pub
        row = snap.get(o.instrument_id)
        if row is None or o.volume not in row[0]:
            return
        sizes, buy_max, sell_min, room_bid, room_ask, fair, x, module = row
        if o.side == "ask" and o.price <= buy_max + 1e-9:
            side, room = "bid", room_bid
        elif o.side == "bid" and o.price >= sell_min - 1e-9:
            side, room = "ask", room_ask
        else:
            return
        seen = time.time_ns()
        if o.order_id in self.sent_oids:
            return
        if seen - pub_ns > FAST_STALE_NS:
            self.skips["stale"] += 1
            return
        with self.lock:
            room -= self.rooms.get((o.instrument_id, side), 0)
            room -= sum(r["size"] for r in self.recs
                        if r["seq"] > pub_seq and r["inst"] == o.instrument_id and r["side"] == side)
            size = min(o.volume, int(room))
            if size < 1:
                self.skips["room"] += 1
                return
            if not self.safe._ex.is_connected():
                self.skips["disconnected"] += 1
                return
            if not self.safe.take_slot(seen):
                self.skips["rate"] += 1
                return
            self.seq += 1
            stamp = getattr(o, "timestamp", None)
            rec = dict(seq=self.seq, inst=o.instrument_id, side=side, size=size, price=o.price, bot_oid=o.order_id,
                       bot_vol=o.volume, fair=fair, x=x, module=module, seen=seen, send=None, reply=None, ok=None,
                       oid=None, err=None,
                       exch=None if stamp is None else int(stamp.timestamp() * 1e6) * 1000)
            self.recs.append(rec)
            self.sent_oids[o.order_id] = seen
        rec["send"] = time.time_ns()
        task = self.loop.create_task(self.e.insert_order(instrument_id=o.instrument_id, price=o.price, volume=size,
                                                         side=side, order_type="ioc"))
        task.add_done_callback(lambda t, rec=rec: self._done(rec, t))

    @staticmethod
    def _done(rec, task):
        try:
            r = task.result()
            rec["ok"], rec["oid"], rec["err"] = bool(r.success), r.order_id, r.error_reason
        except BaseException as exc:
            rec["ok"], rec["err"] = False, f"failed: {type(exc).__name__}: {exc}"
        rec["reply"] = time.time_ns()

    def drain(self):
        """Engine thread: the replied IOCs, in send order (later ones wait for theirs), logged in actions.csv."""
        out = []
        with self.lock:
            while self.recs and self.recs[0]["reply"] is not None:
                out.append(self.recs.popleft())
            if self.recs and time.time_ns() - self.recs[0]["seen"] > 5_000_000_000:   # never replied (reconnect)
                r = self.recs.popleft()
                r["ok"], r["err"], r["reply"] = False, "failed: no reply", time.time_ns()
                out.append(r)
            if len(self.sent_oids) > 5000:
                cut = time.time_ns() - 30_000_000_000
                for k in [k for k, v in self.sent_oids.items() if v <= cut]:   # in place: the engine holds it
                    del self.sent_oids[k]
        g = self.safe._g
        for r in out:
            g._rate_count(r["send"], r["inst"])
            g._log_action(r["send"], "insert", r["inst"], r["oid"], r["side"], r["price"], r["size"], "ioc",
                          bool(r["ok"]), None if r["ok"] else r["err"], (r["reply"] - r["send"]) / 1e6,
                          (r["exch"], r["seen"]))
        return out


class _Pending:
    """Reply of a batched action; result() is valid after the batch is flushed."""

    def __init__(self, resp=None):
        self.resp, self.fut, self.meta = resp, None, None

    def result(self):
        return self.resp


class _OK:
    success, error_reason, order_id = True, None, None


class _Batch:
    """Order actions sent without waiting for each reply. Live (optibook client): each coroutine is
    scheduled on optibook's asyncio loop at once, in call order (so a delete goes out before the insert
    that replaces it); flush() waits for all replies. Elsewhere (sim): actions run synchronously."""

    def __init__(self, safe):
        self.s = safe
        self.items = []
        self.added = {}              # (instrument, side) -> volume inserted in this batch (worst case)
        self.prices = []             # (instrument, side, price) inserted in this batch
        ex = safe._ex
        self.live = hasattr(ex, "_e") and hasattr(ex, "_wrapper")

    def insert(self, instrument_id, *, price, volume, side, order_type="limit"):
        if not self.live:
            return _Pending(self.s.insert_order(instrument_id, price=price, volume=volume, side=side,
                                                order_type=order_type))
        key = (instrument_id, side)
        check = lambda: (self.s._worst_case_error(instrument_id, side, volume + self.added.get(key, 0))
                         or self.s._price_error(instrument_id, price)
                         or self.s._self_trade_error(instrument_id, side, price, self.prices))
        meta = ("insert", instrument_id, None, side, price, volume, order_type)
        p = self.s._submit(meta, lambda e: e.insert_order(instrument_id=instrument_id, price=price, volume=volume,
                                                          side=side, order_type=order_type), check)
        if p.fut is not None:
            self.added[key] = self.added.get(key, 0) + volume
            self.prices.append((instrument_id, side, price))
            self.items.append(p)
        return p

    def amend(self, instrument_id, *, order_id, volume):
        if not self.live:
            return _Pending(self.s.amend_order(instrument_id, order_id=order_id, volume=volume))
        cur = self.s._ex.get_outstanding_orders(instrument_id).get(order_id)

        def check():
            if cur is not None and volume > cur.volume:
                return self.s._worst_case_error(instrument_id, cur.side, volume - cur.volume)
            return None
        meta = ("amend", instrument_id, order_id, cur.side if cur else None, cur.price if cur else None, volume, None)
        p = self.s._submit(meta, lambda e: e.amend_order(instrument_id, order_id, volume), check)
        if p.fut is not None:
            self.items.append(p)
        return p

    def delete(self, instrument_id, *, order_id):
        if not self.live:
            return _Pending(self.s.delete_order(instrument_id, order_id=order_id))
        self.s._inflight.pop(order_id, None)
        meta = ("delete", instrument_id, order_id, None, None, None, None)
        p = self.s._submit(meta, lambda e: e.delete_order(instrument_id, order_id), None)
        if p.fut is not None:
            self.items.append(p)
        return p

    def delete_orders(self, instrument_id):
        if not self.live:
            return _Pending(self.s.delete_orders(instrument_id) or _OK)
        for oid in [k for k, v in self.s._inflight.items() if v[0] == instrument_id]:
            self.s._inflight.pop(oid, None)

        async def remote(e):
            await e.delete_orders(instrument_id)
            return _OK
        meta = ("delete_orders", instrument_id, None, None, None, None, None)
        p = self.s._submit(meta, remote, None)
        if p.fut is not None:
            self.items.append(p)
        return p

    def flush(self):
        for p in self.items:
            try:
                r = p.fut.result(timeout=CALL_TIMEOUT_S)
                err = None if r.success else r.error_reason
            except Exception as e:
                r, err = None, f"failed: {type(e).__name__}: {e}"
                if isinstance(e, TimeoutError):
                    p.fut.cancel()
                    self.s._g.request_reconnect(f"no reply within {CALL_TIMEOUT_S:g} s")
            sent_ns, t0, trig, meta = p.meta
            action, inst, oid, side, price, volume, otype = meta
            if r is not None and getattr(r, "order_id", None) is not None:
                oid = r.order_id
            self.s._g._log_action(sent_ns, action, inst, oid, side, price, volume, otype, err is None, err,
                                  (time.perf_counter() - t0) * 1e3, trig)
            p.resp = r if r is not None else Refused(err)
            if action == "insert" and err is None and otype == "limit":
                self.s._inflight[oid] = (inst, side, price, _clock(self.s._ex))
        self.items = []
        self.added = {}
        self.prices = []
        self.s._g._check_connection(self.s._ex)


BURST_MS = 250                      # spreading window
BURST_FRAC = 0.3                    # at most this share (rounded: 20 -> 6, 22 -> 7, 24 -> 7) inside any BURST_MS
INFLIGHT_MS = 300                   # an insert's order update arrives within ~25 ms (call_ms p99 live)
RECONNECT_REQUESTS = 3              # login + book subscriptions sent by connect()
EXCHANGE_REQUEST_LIMIT = 25
CALL_TIMEOUT_S = 1.0                # a reply slower than this (live p99 ~20 ms) means a dead connection: reconnect
FEED_STALL_NS = 3_000_000_000       # connected, but no info-feed message for this long: reconnect
DISCONNECT_WAIT_S = 1.0             # closing a dropped client may hang on its loop: never wait longer


def burst_cap(per_second):
    """Requests allowed per BURST_MS: 20/s -> 6, 22/s -> 6, 24/s -> 7 (rounded down: run20 was disconnected at 24
    in the second with 6 in the last 250 ms by our own count)."""
    return max(1, int(BURST_FRAC * per_second))


def _snapshot(seq):
    """list(deque) the network thread may append to: retry the copy if it raced (logs16 crash)."""
    for _ in range(5):
        try:
            return list(seq)
        except RuntimeError as e:
            if "mutated during iteration" not in str(e):
                raise
    return None

PRICE_LIMIT_MARGIN = 0.9            # we don't know the exchange's reference price exactly (mid vs last trade)
DEFAULT_PRICE_CHANGE_LIMIT = (5.0, 0.10)


def price_change_limit(definition):
    """(absolute, relative) from an instrument definition's price_change_limit, else the default."""
    pcl = getattr(definition, "price_change_limit", None)
    a, r = getattr(pcl, "absolute_change", None), getattr(pcl, "relative_change", None)
    return (a if a else DEFAULT_PRICE_CHANGE_LIMIT[0], r if r else DEFAULT_PRICE_CHANGE_LIMIT[1])


def price_limit_error(book, definition, price):
    """None if 'price' is within the margin of the price change limit around the book's mid (one side
    only: that side's best price), else the reason."""
    bids, asks = (book.bids, book.asks) if book is not None else ([], [])
    if bids and asks:
        ref = (bids[0].price + asks[0].price) / 2
    elif bids or asks:
        ref = (bids or asks)[0].price
    else:
        return "refused: no book to check the price change limit"
    lim_abs, lim_rel = price_change_limit(definition)
    allowed = PRICE_LIMIT_MARGIN * min(lim_abs, lim_rel * ref)
    if abs(price - ref) > allowed:
        return f"refused: price {price} is {abs(price - ref):.2f} from mid {ref:.2f} (allowed {allowed:.2f})"
    return None


# words in a failed login's error that mean we are blocked; the exact optibook text is not known
BLACKLIST_WORDS = ("blacklist", "black list", "banned", "blocked")


class SafeExchange:
    """Delegates everything to the real (or sim) exchange; order actions are checked and logged."""

    def __init__(self, exchange, guard):
        self._ex = exchange
        self._g = guard
        self._sent = deque()
        self._rate_lock = threading.RLock()   # the fast path (network thread) sends too: check + append atomically
        self.fast = None             # FastPath (live, --fast-path): 625 / futures-bot IOCs from the network thread
        self._inflight = {}          # order id -> (inst, side, price, ns): inserted, not yet in get_outstanding_orders
        self._cursor = {}            # (feed, instrument) -> last object returned by our own poll

    def __getattr__(self, name):   # getters, sim_time_ns, ... go straight through
        return getattr(self._ex, name)

    def _live(self):
        return hasattr(self._ex, "_e") and hasattr(self._ex, "_wrapper") and not hasattr(self._ex, "sim_time_ns")

    # ---- latency instrumentation (live): the strategy's view of the info feed ----
    def feed_pending(self):
        """An info-feed message arrived since the loop last woke (the next pass would see it)."""
        feed = self._g.feed
        return feed is not None and feed.evt.is_set()

    def feed_recv_ns(self, exch_us):
        """Local receive ns of the feed message with this exchange timestamp (us, +-1), or None."""
        feed = self._g.feed
        if feed is None or exch_us is None:
            return None
        recv = feed.recv
        return recv.get(exch_us) or recv.get(exch_us - 1) or recv.get(exch_us + 1)

    def loop_trigger(self):
        """(exchange ts ns, local receive ns) of the message that woke this pass."""
        return self._g.trigger

    # ---- race-free reads of the client's trade deques (its network thread appends while we read) ----
    def _history(self, client, attr):
        store = getattr(client, attr, None) if client is not None else None
        return store if isinstance(store, dict) else None

    def _poll(self, kind, instrument_id, client, attr, fallback):
        """Our own cursor (the last object returned, by identity) instead of optibook's index cursor: its
        list(islice(...)) races with the network thread (logs16: 'deque mutated during iteration') and its index
        shifts when the capped deque evicts. Eviction only drops older items, so everything after our last item,
        or the whole copy if that item was evicted, is new."""
        store = self._history(client, attr)
        if store is None:
            return fallback(instrument_id)
        items = _snapshot(store.get(instrument_id, ()))
        if items is None:
            return []                    # the cursor is unchanged: the next poll returns these too
        key = (kind, instrument_id)
        last = self._cursor.get(key)
        start = 0
        if last is not None:
            for i in range(len(items) - 1, -1, -1):
                if items[i] is last:
                    start = i + 1
                    break
        if items:
            self._cursor[key] = items[-1]
        return items[start:]

    def poll_new_order_events(self, instrument_id):
        """The public per-order feed (InfoClient subscribed with book_update_type ["price", "order"]), race-free."""
        info = getattr(self._ex, "_i", None)
        if info is None or not hasattr(info, "poll_new_orders"):
            return []
        return self._poll("order", instrument_id, info, "_order_history", info.poll_new_orders)

    def poll_new_trades(self, instrument_id):
        return self._poll("own", instrument_id, getattr(self._ex, "_e", None), "_trade_history",
                          self._ex.poll_new_trades)

    def poll_new_trade_ticks(self, instrument_id):
        return self._poll("tick", instrument_id, getattr(self._ex, "_i", None), "_trade_tick_history",
                          self._ex.poll_new_trade_ticks)

    def get_trade_history(self, instrument_id):
        store = self._history(getattr(self._ex, "_e", None), "_trade_history")
        if store is None:
            return self._ex.get_trade_history(instrument_id)
        return _snapshot(store.get(instrument_id, ())) or []

    def get_trade_tick_history(self, instrument_id):
        store = self._history(getattr(self._ex, "_i", None), "_trade_tick_history")
        if store is None:
            return self._ex.get_trade_tick_history(instrument_id)
        return _snapshot(store.get(instrument_id, ())) or []

    def batch(self):
        return _Batch(self)

    def _submit(self, meta, coro_fn, check):
        """Check (rate, connected, worst case) and schedule the coroutine on optibook's loop without
        waiting. Returns a _Pending: with .fut set when sent, or resolved to Refused."""
        err = None if self.rate_available() > 0 else "refused: local rate limit"
        if err is None and not self._ex.is_connected():
            err = "refused: not connected"
        if err is None and check is not None:
            err = check()
        sent_ns = _clock(self._ex)
        trig = self._g.trigger
        if err is None and not self.take_slot(sent_ns):
            err = "refused: local rate limit"
        if err is not None:
            action, inst, oid, side, price, volume, otype = meta
            self._g._log_action(sent_ns, action, inst, oid, side, price, volume, otype, False, err, 0.0, trig)
            return _Pending(Refused(err))
        self._g._rate_count(sent_ns, meta[1])
        if self.fast is not None and meta[0] == "insert":
            self.fast.consume(meta[1], meta[3], meta[5])
        p = _Pending()
        p.meta = (sent_ns, time.perf_counter(), trig, meta)
        p.fut = asyncio.run_coroutine_threadsafe(coro_fn(self._ex._e), self._ex._wrapper.get_loop())
        return p

    # ---- checks ----
    def take_slot(self, sent_ns):
        """Atomically: a request slot is free (rolling second and burst) -> count it. Both threads use this."""
        with self._rate_lock:
            if self.rate_available() <= 0:
                return False
            self._sent.append(sent_ns)
            return True

    def rolling_rate_available(self, limit=None):
        with self._rate_lock:
            now = _clock(self._ex)
            while self._sent and self._sent[0] <= now - 1_000_000_000:
                self._sent.popleft()
            cap = self._g.max_actions_per_s
            return (cap if limit is None else limit) - len(self._sent)

    def rate_available(self):
        with self._rate_lock:
            rolling = self.rolling_rate_available()
            now = _clock(self._ex)
            cap = self._g.max_actions_per_s
            burst = sum(1 for t in self._sent if t > now - BURST_MS * 1_000_000)
            return min(rolling, burst_cap(cap) - burst)

    @property
    def hedged_breach_count(self):
        return self._g.hedged_breach_count

    def hedged_reports_since(self, index):
        return self._g._hedged_reports[index:]

    def log_taker_recovery(self, event, detail):
        self._g._event(self._ex, event, detail)

    def taker_execution_snapshot(self, stocks, include_trades):
        """Local snapshot on the execution loop, after each trade's accounting update."""
        ex = self._ex

        def snapshot():
            return (_clock(ex), ex.get_positions(), {s: ex.get_outstanding_orders(s) for s in stocks},
                    {s: ex.get_last_price_book(s) for s in stocks},
                    {s: ex.get_trade_history(s) for s in stocks} if include_trades else {})

        if hasattr(ex, "sim_time_ns"):
            return snapshot()
        wrapper = getattr(ex, "_wrapper", None)
        if wrapper is None or not wrapper.get_loop().is_running() or not ex.is_connected():
            return None

        async def read():
            return snapshot()

        task = read()
        try:
            future = asyncio.run_coroutine_threadsafe(task, wrapper.get_loop())
        except RuntimeError:
            task.close()
            return None
        try:
            return future.result(timeout=.020)
        except TimeoutError:
            future.cancel()
            return None

    def count_requests(self, n):
        """Requests sent outside the order API (connect: login + subscriptions)."""
        now = _clock(self._ex)
        with self._rate_lock:
            for _ in range(n):
                self._sent.append(now)
        self._g._rate_count(now, "connect", n)

    def _price_error(self, instrument_id, price):
        defs = self._g._defs
        if defs is None:
            defs = self._g._defs = self._ex.get_instruments()
        return price_limit_error(self._ex.get_last_price_book(instrument_id), defs.get(instrument_id), price)

    def _self_trade_error(self, instrument_id, side, price, batch_prices=()):
        """The exchange rejects (and may disconnect on) an order that would trade with our own order:
        resting ones, inserts whose order update has not arrived yet, and inserts in this batch."""
        outstanding = self._ex.get_outstanding_orders(instrument_id)
        now = _clock(self._ex)
        # until the order update arrives, or INFLIGHT_MS: an order that filled completely never shows up as
        # outstanding (live 4 Dec: a 2 s wait blocked the hedges of fully filled quotes 8,500 times)
        for oid, v in list(self._inflight.items()):
            if oid in outstanding or now - v[3] > INFLIGHT_MS * 1_000_000:
                del self._inflight[oid]
        own = [(o.side, o.price) for o in outstanding.values()]
        own += [(sd, px) for i, sd, px, _ in self._inflight.values() if i == instrument_id]
        own += [(sd, px) for i, sd, px in batch_prices if i == instrument_id]
        for sd, px in own:
            if sd != side and (price >= px - 1e-9 if side == "bid" else price <= px + 1e-9):
                return f"refused: would self-trade with own {sd} {px}"
        return None

    def _worst_case_error(self, instrument_id, side, extra):
        pos = self._ex.get_positions().get(instrument_id, 0)
        open_vol = sum(o.volume for o in self._ex.get_outstanding_orders(instrument_id).values() if o.side == side)
        worst = pos + open_vol + extra if side == "bid" else pos - open_vol - extra
        if abs(worst) > self._g.max_pos:
            return f"refused: worst case {worst} beyond max_pos {self._g.max_pos}"
        return None

    def _call(self, call, coro):
        """Live: run the client coroutine on its loop and wait at most CALL_TIMEOUT_S (optibook's synchronous
        call waits forever). Elsewhere (sim, fakes): the plain call."""
        if coro is None or not self._live():
            return call()
        if not self._ex.is_connected():
            raise ConnectionError("not connected")
        fut = asyncio.run_coroutine_threadsafe(coro(self._ex._e), self._ex._wrapper.get_loop())
        try:
            return fut.result(timeout=CALL_TIMEOUT_S)
        except TimeoutError:
            fut.cancel()
            self._g.request_reconnect(f"no reply within {CALL_TIMEOUT_S:g} s")
            raise

    def _do(self, action, instrument_id, call, check=None, order_id=None, side=None, price=None,
            volume=None, order_type=None, coro=None):
        err = None if self.rate_available() > 0 else "refused: local rate limit"
        if err is None and check is not None:
            err = check()
        t0 = time.perf_counter()
        sent_ns = _clock(self._ex)
        if err is None and not self.take_slot(sent_ns):
            err = "refused: local rate limit"
        if err is None:
            self._g._rate_count(sent_ns, instrument_id)
            if self.fast is not None and action == "insert":
                self.fast.consume(instrument_id, side, volume)
            try:
                r = self._call(call, coro)
            except Exception as e:   # the client asserts when disconnected; remote errors raise
                r, err = None, f"failed: {type(e).__name__}: {e}"
            if r is not None and not r.success:
                err = r.error_reason
            if r is not None and getattr(r, "order_id", None) is not None:
                order_id = r.order_id
            ok = err is None
            if ok and action == "insert" and order_type == "limit":
                self._inflight[order_id] = (instrument_id, side, price, _clock(self._ex))
        else:
            r, ok = None, False
        self._g._log_action(sent_ns, action, instrument_id, order_id, side, price, volume, order_type, ok, err,
                            (time.perf_counter() - t0) * 1e3, self._g.trigger)
        self._g._check_connection(self._ex)
        if r is None:
            return Refused(err)
        return r

    # ---- order actions ----
    def insert_order(self, instrument_id, *, price, volume, side, order_type="limit"):
        return self._do("insert", instrument_id,
                        lambda: self._ex.insert_order(instrument_id, price=price, volume=volume, side=side,
                                                      order_type=order_type),
                        check=lambda: (self._worst_case_error(instrument_id, side, volume)
                                       or self._price_error(instrument_id, price)
                                       or self._self_trade_error(instrument_id, side, price)),
                        side=side, price=price, volume=volume, order_type=order_type,
                        coro=lambda e: e.insert_order(instrument_id=instrument_id, price=price, volume=volume,
                                                      side=side, order_type=order_type))

    def amend_order(self, instrument_id, *, order_id, volume):
        cur = self._ex.get_outstanding_orders(instrument_id).get(order_id)

        def check():
            if cur is not None and volume > cur.volume:
                return self._worst_case_error(instrument_id, cur.side, volume - cur.volume)
            return None

        return self._do("amend", instrument_id,
                        lambda: self._ex.amend_order(instrument_id, order_id=order_id, volume=volume),
                        check=check, order_id=order_id, side=cur.side if cur else None,
                        price=cur.price if cur else None, volume=volume,
                        coro=lambda e: e.amend_order(instrument_id, order_id, volume))

    def delete_order(self, instrument_id, *, order_id):
        self._inflight.pop(order_id, None)
        return self._do("delete", instrument_id,
                        lambda: self._ex.delete_order(instrument_id, order_id=order_id), order_id=order_id,
                        coro=lambda e: e.delete_order(instrument_id, order_id))

    def delete_orders(self, instrument_id):
        class _Ok:
            success, error_reason = True, None

        def call():
            self._ex.delete_orders(instrument_id)
            return _Ok()

        async def remote(e):
            await e.delete_orders(instrument_id)
            return _Ok()

        r = self._do("delete_orders", instrument_id, call, coro=remote)
        return None if r.success else r


class _LimitHandler(logging.Handler):
    """Captures optibook's limit-checker notifications (logged on its network thread) into limits.csv."""
    LINE = re.compile(r"instrument=(\S+) limit_name=(\S+) limit_value=([-\d.]+), your_value=([-\d.eE]+)")

    def __init__(self, guard):
        super().__init__(logging.INFO)
        self.g = guard

    def emit(self, record):
        try:
            msg = record.getMessage()
            if "disconnect" in msg.lower() and "Notification [" not in msg:
                # optibook's own reason (forced disconnect, closed connection), with our request rate then
                self.g._event(None, "client_log", f"{record.levelname}: {msg[:300]}; {self.g.rate_detail()}")
                return
            if "Notification [" not in msg:
                return
            t = time.time_ns()
            kinds = re.findall(r"^\[(\w+)\]\s*$", msg, re.M)          # e.g. [per_underlying_hedged]
            kind = ",".join(kinds)
            if "per_underlying_hedged" in kinds:
                # Publish one immutable entry per notice, even when it has no parseable rows.
                sections = re.split(r"^\[(\w+)\][ \t]*\r?$", msg, flags=re.M)
                reported = frozenset(row[0] for name, body in zip(sections[1::2], sections[2::2])
                                     if name == "per_underlying_hedged" for row in self.LINE.findall(body))
                exchange = self.g.exchange
                self.g._hedged_reports.append((_clock(exchange) if exchange is not None else None, reported))
            try:
                pos = {k: v for k, v in self.g.exchange.get_positions().items() if v} if self.g.exchange else {}
            except Exception:
                pos = {}
            rows = self.LINE.findall(msg)
            self.g.limit_breaches += 1
            for inst, name, lim, val in rows or [("", "", "", "")]:
                self.g._limits.write([t, _utc(t), kind, inst, name, lim, val, json.dumps(pos, sort_keys=True)])
        except Exception:      # logging must never break the client
            pass


class Guard:
    def __init__(self, strategy, max_pos=30, max_loss=500.0, max_disconnects=2, max_actions_per_s=20,
                 log_dir="logs", pnl_every_s=1.0, duration_s=None, shutdown_timeout_s=10.0,
                 exchange_factory=None, check_every_ms=100, loss_avg_s=0.0, max_realised_loss=None,
                 end_at_ns=None, cancel_on_start=False):
        """exchange_factory: callable returning a new, unconnected Exchange. If given, every reconnect
        uses a fresh client (a dropped client can keep stale state); if None, the same one reconnects.
        end_at_ns: absolute stop time (wall clock), so a restarted process keeps the original end.
        cancel_on_start: delete every instrument's orders before the strategy's first pass (a restart after a
        crash or stall: the previous process may have left resting orders this client does not know)."""
        self.strategy = strategy
        self.exchange_factory = exchange_factory
        self.trigger = (None, None)     # (exchange ts, local receive ns) of the message that woke this tick
        self.feed = None                # EventFeed, set by the runner; re-attached on reconnect
        self.fast_path = False          # FastPath on the live client (runner --fast-path)
        self.check_every_ns = int(check_every_ms * 1e6)
        self._next_check_ns = 0
        self.exchange = None            # the client in use (replaced on reconnect)
        self._next_reconnect_ns = 0
        self._reconnect_wait_s = 1.0
        self.max_pos = max_pos
        self.max_loss = max_loss
        self.max_realised_loss = max_realised_loss
        self.realised = 0.0
        self._book = None                # instrument -> [position, average cost] (realised pnl accounting)
        self._defs = None                # instrument definitions (price change limits), fetched once
        self.loss_avg_ns = int(loss_avg_s * 1e9)
        self._pnl_win = deque()          # (ns, pnl) over the last loss_avg_s
        self.avg_pnl = None
        self.max_disconnects = max_disconnects
        self.max_actions_per_s = max_actions_per_s
        self.pnl_every_ns = int(pnl_every_s * 1e9)
        self.duration_ns = int(duration_s * 1e9) if duration_s else None
        self.end_at_ns = end_at_ns
        self._replacing = False          # the client in use was closed for a forced reconnect
        self._start_cancel = None if not cancel_on_start else True
        self._force_reconnect = None     # reason, set by request_reconnect (feed stall, unanswered call)
        self.watchdog = None             # live_runner.Watchdog, given grace during connect()
        self.shutdown_timeout_ns = int(shutdown_timeout_s * 1e9)

        os.makedirs(log_dir, exist_ok=True)
        self.log_dir = log_dir
        self._actions = _Csv(os.path.join(log_dir, "actions.csv"),
                             ["time_ns", "time_utc", "action", "instrument_id", "order_id", "side", "price",
                              "volume", "order_type", "success", "error", "call_ms", "trigger_exch_ns",
                              "react_us", "exch_to_send_us"])
        self._fills = _Csv(os.path.join(log_dir, "fills.csv"),
                           ["time_ns", "time_utc", "instrument_id", "side", "price", "volume", "order_id",
                            "trade_id"])
        self._events = _Csv(os.path.join(log_dir, "events.csv"), ["time_ns", "time_utc", "event", "detail"])
        self._rate = _Csv(os.path.join(log_dir, "rate.csv"),
                          ["second_ns", "time_utc", "sent", "refused_rate", "budget", "by_instrument"])
        self._rate_sec, self._rate_n = None, {}
        self._social = _Csv(os.path.join(log_dir, "social.csv"),
                            ["recv_ns", "recv_utc", "exch_ns", "exch_utc", "post", "meta_data"])
        self._limits = _Csv(os.path.join(log_dir, "limits.csv"),
                            ["time_ns", "time_utc", "kind", "instrument", "limit_name", "limit_value", "value",
                             "positions"])
        self.limit_breaches = 0
        self._hedged_reports = []
        logging.getLogger("optibook").addHandler(_LimitHandler(self))
        self._seen_posts = deque(maxlen=5000)   # (exchange ns, post): a fresh client after a reconnect may repeat
        self._pnl = None   # opened at the first snapshot, when the instrument list is known

        self.safe = None
        self.stopped = False
        self.kill_reason = None
        self.disconnects = 0
        self.peak_pnl = None
        self.last_pnl = None
        self._was_connected = True
        self._seen_trades = {}
        self._start_ns = None
        self._next_pnl_ns = 0
        self._kill_started_ns = None
        self.slack = 0.05
        self._flatten_sent = {}

    # ---- logging ----
    def _log_action(self, t, action, inst, oid, side, price, volume, order_type, ok, err, call_ms,
                    trig=(None, None)):
        exch, recv = trig if trig else (None, None)
        if not ok and err and err.startswith("refused: local rate"):
            self._rate_count(t, inst, key="refused")
        self._actions.write([t, _utc(t), action, inst, oid, side, price, volume, order_type, ok, err,
                             round(call_ms, 3), exch,
                             None if recv is None else round((t - recv) / 1e3, 1),
                             None if exch is None else round((t - exch) / 1e3, 1)])

    def _rate_count(self, t, inst, n=1, key="sent"):
        """Per-second request counts for rate.csv (written when the next second starts)."""
        sec = t // 1_000_000_000
        if sec != self._rate_sec:
            self._rate_flush()
            self._rate_sec = sec
        self._rate_n[(key, inst)] = self._rate_n.get((key, inst), 0) + n

    def _rate_flush(self):
        if self._rate_sec is None or not self._rate_n:
            return
        t = self._rate_sec * 1_000_000_000
        sent = sum(v for (k, _), v in self._rate_n.items() if k == "sent")
        refused = sum(v for (k, _), v in self._rate_n.items() if k == "refused")
        by = " ".join(f"{i}={v}" for (k, i), v in sorted(self._rate_n.items(), key=lambda kv: -kv[1]) if k == "sent")
        self._rate.write([t, _utc(t), sent, refused, self.max_actions_per_s, by])
        self._rate_n = {}

    def _event(self, ex, event, detail="", console=True):
        t = _clock(ex) if ex is not None else time.time_ns()
        self._events.write([t, _utc(t), event, detail])
        if console:
            try:
                print(f"[guard] {_utc(t)} {event} {detail}", file=sys.stderr, flush=True)
            except Exception:     # a broken console must never stop trading
                pass

    def rate_detail(self):
        """Requests we sent in the last 1 s and 250 ms (for disconnect diagnosis)."""
        safe = self.safe
        if safe is None:
            return "rate n/a"
        now = time.time_ns() if safe._live() else _clock(safe._ex)
        with safe._rate_lock:
            sent = list(safe._sent)
        return (f"sent last 1s {sum(1 for t in sent if t > now - 1_000_000_000)}, "
                f"last 250ms {sum(1 for t in sent if t > now - BURST_MS * 1_000_000)}")

    def request_reconnect(self, reason):
        """Replace the client at the start of the next pass (a stalled feed or an unanswered call)."""
        if self._force_reconnect is None:
            self._force_reconnect = reason

    @property
    def hedged_breach_count(self):
        return len(self._hedged_reports)

    def _log_fills(self, ex):
        reader = self.safe if self.safe is not None and self.safe._ex is ex else ex
        for inst in ex.get_positions():
            seen = self._seen_trades.setdefault(inst, deque(maxlen=1000))
            for tr in reader.get_trade_history(inst):
                if tr.trade_id in seen:
                    continue
                seen.append(tr.trade_id)
                self._realise(ex, inst, tr.volume if tr.side == "bid" else -tr.volume, tr.price)
                ns = int(tr.timestamp.timestamp() * 1e9)
                self._fills.write([ns, _utc(ns), tr.instrument_id, tr.side, tr.price, tr.volume, tr.order_id,
                                   tr.trade_id])

    def _realise(self, ex, inst, q, px):
        """Average-cost accounting of one own fill (q > 0 bought); adds closed lots' pnl to self.realised."""
        if self._book is None:
            self._book = {}
        pos, avg = self._book.get(inst, [0, 0.0])
        if avg is None:                          # held at start without a mid: cost it at this fill
            avg = px
        if pos == 0 or (pos > 0) == (q > 0):
            n = pos + q
            avg = (avg * abs(pos) + px * abs(q)) / abs(n)
        else:
            closed = min(abs(q), abs(pos))
            self.realised += closed * (px - avg) * (1 if pos > 0 else -1)
            n = pos + q
            if n != 0 and (n > 0) != (pos > 0):      # flipped: the rest opens at px
                avg = px
        self._book[inst] = [n, avg if n else 0.0]

    def _rebase_book(self, ex):
        """Positions as they are now, costed at mid (start, or after a reconnect); realised pnl so far is kept."""
        try:
            mids = self._mids(ex)
            self._book = {i: [v, mids.get(i)] for i, v in ex.get_positions().items() if v}
        except Exception:                        # bookkeeping must never stop trading
            self._book = {}

    def _log_social(self, ex):
        poll = getattr(ex, "poll_new_social_media_feeds", None)
        if poll is None:
            return
        try:
            posts = poll()
        except Exception as e:            # logging must never stop trading
            self._event(ex, "social_feed_error", f"{type(e).__name__}: {e}")
            return
        now = time.time_ns()
        for p in posts or []:
            ts = getattr(p, "timestamp", None)
            ns = int(ts.timestamp() * 1e9) if ts is not None else None
            key = (ns, p.post)
            if key in self._seen_posts:
                continue
            self._seen_posts.append(key)
            self._social.write([now, _utc(now), ns, None if ns is None else _utc(ns), p.post,
                                getattr(p, "meta_data", "")])

    def _mids(self, ex):
        mids = {}
        for inst in ex.get_positions():
            b = ex.get_last_price_book(inst)
            if b is not None and b.bids and b.asks:
                mids[inst] = (b.bids[0].price + b.asks[0].price) / 2
        return mids

    def _pnl_check(self, ex, now):
        pnl = ex.get_pnl(valuations=self._mids(ex))   # falls back to last traded price per instrument
        if pnl is None:
            return
        self.last_pnl = pnl
        judged = pnl
        if self.loss_avg_ns > 0:
            w = self._pnl_win
            w.append((now, pnl))
            while w[0][0] < now - self.loss_avg_ns:
                w.popleft()
            judged = self.avg_pnl = sum(v for _, v in w) / len(w)
        self.peak_pnl = judged if self.peak_pnl is None else max(self.peak_pnl, judged)
        if now >= self._next_pnl_ns:
            self._next_pnl_ns = now + self.pnl_every_ns
            pc = ex.get_positions_and_cash()
            insts = sorted(pc)
            if self._pnl is None:
                self._pnl = _Csv(os.path.join(self.log_dir, "pnl.csv"),
                                 ["time_ns", "time_utc", "pnl_mid", "pnl_last_traded", "peak_pnl", "cash", "pnl_avg",
                                  "realised"] + [f"pos_{i}" for i in insts])
            ltp = ex.get_pnl()
            self._pnl.write([now, _utc(now), round(pnl, 4), None if ltp is None else round(ltp, 4),
                             round(self.peak_pnl, 4), round(sum(v["cash"] for v in pc.values()), 4),
                             None if self.avg_pnl is None else round(self.avg_pnl, 4), round(self.realised, 4)]
                            + [pc[i]["volume"] for i in insts])
        if self.max_realised_loss is not None and self.realised < -self.max_realised_loss:
            self._kill(ex, f"realised pnl {self.realised:.2f} since start is below -{self.max_realised_loss}")
        if judged < self.peak_pnl - self.max_loss:
            what = f"{self.loss_avg_ns / 1e9:.0f} s average pnl" if self.loss_avg_ns > 0 else "pnl"
            self._kill(ex, f"{what} {judged:.2f} is more than {self.max_loss} below peak {self.peak_pnl:.2f}")

    def _check_connection(self, ex):
        connected = ex.is_connected()
        if self._was_connected and not connected:
            self.disconnects += 1
            self._event(ex, "disconnected", f"count {self.disconnects}; {self.rate_detail()}")
            if self.disconnects >= self.max_disconnects:
                self._kill(ex, f"disconnected {self.disconnects} times")
        self._was_connected = connected

    def _kill(self, ex, reason):
        if self.kill_reason is None:
            self.kill_reason = reason
            self._kill_started_ns = _clock(ex)
            self._event(ex, "kill_switch", reason)

    # ---- main entry ----
    def on_tick(self, exchange):
        if self.stopped:
            return
        if self.safe is None:
            self.safe = SafeExchange(exchange, self)
            if self.fast_path:
                fast = FastPath(self.safe)
                if fast.attach(exchange):
                    self.safe.fast = fast
                    self._event(exchange, "fast_path", "625 / futures-bot IOCs from the network thread")
                else:
                    self._event(exchange, "fast_path", "not attached (no optibook info client)")
            self._start_ns = _clock(exchange)
            self._event(exchange, "start", type(self.strategy).__name__)
            self._rebase_book(exchange)
        exchange = self.exchange = self.exchange or exchange
        ex = self.safe
        self._check_connection(exchange)
        if self._force_reconnect is None and self.feed is not None and exchange.is_connected():
            silent = self.feed.silent_ns(time.time_ns())
            if silent > FEED_STALL_NS:
                self.request_reconnect(f"feed silent for {silent / 1e9:.1f} s")
        if self._force_reconnect is not None:
            reason, self._force_reconnect = self._force_reconnect, None
            if not self._replacing:
                self._event(exchange, "forced_reconnect", f"{reason}; {self.rate_detail()}")
                self.disconnects += 1
                self._was_connected = False
                self._replacing = True
                if self.disconnects >= self.max_disconnects:
                    self._kill(exchange, f"disconnected {self.disconnects} times")
                self._close_async(exchange)
        if self._replacing or not exchange.is_connected():
            exchange = self._reconnect(exchange, force=self._replacing)
            if exchange is None:
                return
        now = _clock(exchange)
        if self.duration_ns is not None and now - self._start_ns >= self.duration_ns:
            self._kill(exchange, "duration reached")
        if self.end_at_ns is not None and time.time_ns() >= self.end_at_ns:
            self._kill(exchange, "end time reached")
        if self.kill_reason is not None:
            self._log_fills(exchange)
            self._log_social(exchange)
            self._pnl_check(exchange, now)
            self._shutdown_step(exchange)
            return
        if self._start_cancel is not None and not self._cancel_step(exchange):
            return
        try:
            self.strategy.on_tick(ex)
        except Exception as exc:
            if not exchange.is_connected():
                # a disconnect (e.g. "someone else logged in", live22) mid-pass: the client's calls assert
                # "Cannot call function until connected". Reconnect on the next pass and resume, not exit 75.
                self._event(exchange, "strategy_disconnected", f"{type(exc).__name__}: {exc}; reconnecting")
            else:
                traceback.print_exc()
                self._kill(exchange, "strategy raised: " + traceback.format_exc(limit=1).strip().splitlines()[-1])
        self._check_connection(exchange)   # a disconnect inside the strategy's calls
        # bookkeeping off the reaction path: after the strategy, at most every check_every_ms
        now = _clock(exchange)
        if now >= self._next_check_ns:
            self._next_check_ns = now + self.check_every_ns
            self._log_fills(exchange)
            self._log_social(exchange)
            self._pnl_check(exchange, now)

    def _cancel_step(self, exchange):
        """Restart: delete_orders on every instrument except plain stocks (the strategies rest no orders there),
        within the rate limit. True when done."""
        if self._start_cancel is True:
            defs = exchange.get_instruments()
            self._start_cancel = sorted(n for n, d in defs.items()
                                        if getattr(d.instrument_type, "name", d.instrument_type) != "STOCK"
                                        or n.endswith("_DUAL"))
            self._event(exchange, "restart_cancel", f"{len(self._start_cancel)} instruments")
        while self._start_cancel and self.safe.rate_available() > 0:
            self.safe.delete_orders(self._start_cancel.pop())
        if self._start_cancel:
            return False
        self._start_cancel = None
        return True

    def _close_async(self, old):
        """Disconnect a client we are replacing without waiting on it: optibook's disconnect() blocks until its
        loop answers, which a wedged loop never does."""
        t = threading.Thread(target=self._close_quietly, args=(old,), daemon=True)
        t.start()
        t.join(DISCONNECT_WAIT_S)

    @staticmethod
    def _close_quietly(old):
        try:
            old.disconnect()
        except BaseException:
            pass

    def _reconnect(self, old, force=False):
        """Reconnect with a fresh client. Blacklisted -> stop for good (retrying cannot help and may
        extend the ban); other failures -> retry with backoff 1, 2, 4 ... 30 s. force: the old client looks
        connected but is not usable (it was closed by _close_async)."""
        now = time.time_ns()
        if (now < self._next_reconnect_ns
                or self.safe.rolling_rate_available(EXCHANGE_REQUEST_LIMIT) < RECONNECT_REQUESTS):
            return None
        new = self.exchange_factory() if self.exchange_factory else old
        if self.watchdog is not None:
            self.watchdog.grace(6.0)
        try:
            new.connect()
        except Exception as e:
            self.safe.count_requests(RECONNECT_REQUESTS)
            msg = f"{type(e).__name__}: {e}"
            if any(k in msg.lower() for k in BLACKLIST_WORDS):
                self._event(old, "blacklisted", msg + " -- not retrying")
                self.kill_reason = self.kill_reason or "blacklisted"
                self.stopped = True
                return None
            self._event(old, "reconnect_failed", f"{msg}; retry in {self._reconnect_wait_s:.0f} s")
            self._next_reconnect_ns = now + int(self._reconnect_wait_s * 1e9)
            self._reconnect_wait_s = min(30.0, self._reconnect_wait_s * 2)
            return None
        if new is not old and not force:
            self._close_async(old)
        self.exchange = new
        self.safe._ex = new
        self.safe._inflight = {}
        self.safe.count_requests(RECONNECT_REQUESTS)
        # pnl after a reconnect is not comparable with before: an exchange restart (4 Dec 15:28) comes back with
        # an empty account (pnl 0), which the loss check read as a 264k drop. Rebase the peak and the average.
        self.peak_pnl, self.avg_pnl = None, None
        self._pnl_win.clear()
        self._rebase_book(new)           # realised pnl is kept (round start); positions re-costed at mid
        self._event(new, "pnl_rebased", f"positions after reconnect: {sum(1 for v in new.get_positions().values() if v)} non-zero")
        if hasattr(self.strategy, "on_reconnect"):
            self.strategy.on_reconnect(new)
        if self.feed is not None:
            self.feed.attach(new)
        if self.safe.fast is not None and not self.safe.fast.attach(new):
            self.safe.fast = None
        self._reconnect_wait_s = 1.0
        self._was_connected = True
        self._replacing = False
        self._event(new, "reconnected", "fresh client" if new is not old else "same client")
        return new

    def _pairs(self, ex):
        insts = set(ex.get_positions())
        return [(i[:-5], i) for i in insts if i.endswith("_DUAL") and i[:-5] in insts]

    def _group_imbalance(self, ex, orig, dual, option_delta=0.0):
        """Delta of X + X_DUAL + the futures on X (delta exp(0.03 * tau) per lot)."""
        pos = ex.get_positions()
        imb = pos.get(orig, 0) + pos.get(dual, 0) + option_delta
        defs = ex.get_instruments()
        now_s = _clock(ex) / 1e9
        for n, d in defs.items():
            t = getattr(d.instrument_type, "name", d.instrument_type)
            if t == "STOCK_FUTURE" and d.base_instrument_id == orig and pos.get(n, 0):
                exp = d.expiry if d.expiry.tzinfo else d.expiry.replace(tzinfo=timezone.utc)
                imb += pos[n] * math.exp(0.03 * (exp.timestamp() - now_s) / (365 * 86400))
        return int(round(imb))

    def _close_index_group(self, exchange, option_deltas=None):
        """OB5X group: delta = ETF * multiplier + index futures * exp(0.03 tau); closed with an IOC in the
        index future with most room, one tick through the best price. Returns True if an order was sent."""
        pos = exchange.get_positions()
        if not any(pos.values()):
            return False
        defs = exchange.get_instruments()
        now_s = _clock(exchange) / 1e9
        delta, futs = 0.0, {}
        linear_by_index, futures_by_index = {}, {}
        for n, d in defs.items():
            t = getattr(d.instrument_type, "name", d.instrument_type)
            index = getattr(d, "index_id", None)
            if t == "INDEX_TRACKING_ETF":
                leg_delta = pos.get(n, 0) * d.etf_multiplier
            elif t == "INDEX_FUTURE":
                exp = d.expiry if d.expiry.tzinfo else d.expiry.replace(tzinfo=timezone.utc)
                futs[n] = math.exp(0.03 * (exp.timestamp() - now_s) / (365 * 86400))
                futures_by_index.setdefault(index, {})[n] = futs[n]
                leg_delta = pos.get(n, 0) * futs[n]
            else:
                continue
            delta += leg_delta
            linear_by_index[index] = linear_by_index.get(index, 0.0) + leg_delta
        if option_deltas and option_deltas.keys() & futures_by_index.keys():
            busy = False
            for index, futures in futures_by_index.items():
                option_delta = option_deltas.get(index, 0.0)
                if option_delta is None:
                    busy = True
                    continue
                busy = self._send_index_hedge(exchange, defs, pos, futures, linear_by_index[index] + option_delta,
                                              has_options=index in option_deltas) or busy
            return busy
        return self._send_index_hedge(exchange, defs, pos, futs, delta, has_options=False)

    def _send_index_hedge(self, exchange, defs, pos, futs, delta, has_options):
        if not futs or abs(delta) < 1:
            return False
        side = "ask" if delta > 0 else "bid"
        room = {f: self.max_pos + pos.get(f, 0) if side == "ask" else self.max_pos - pos.get(f, 0) for f in futs}
        f = max(room, key=room.get)
        vol = min(int(round(abs(delta) / futs[f])), room[f])
        book = exchange.get_last_price_book(f)
        lv = (book.bids if side == "ask" else book.asks) if book else None
        if not lv or vol <= 0:
            return has_options
        tick = defs[f].tick_size
        px = lv[0].price - tick if side == "ask" else lv[0].price + tick
        self.safe.insert_order(f, price=round(px, 2), volume=vol, side=side, order_type="ioc")
        return True

    def _shutdown_step(self, exchange):
        """On stop: delete all orders, no flattening, exit (positions are valued at mid anyway; closing them
        pays the spread, and closing group imbalances pushed ASML / ASML_DUAL to -100). Called every loop until
        no order is left (deletes obey the rate limit) or shutdown_timeout_s has passed."""
        ex = self.safe
        busy = False
        for inst in exchange.get_positions():
            if exchange.get_outstanding_orders(inst):
                busy = True
                ex.delete_orders(inst)
        if not busy and getattr(self.strategy, "_option_strategies", None):
            value_options = getattr(self.strategy, "shutdown_option_deltas", None)
            option_deltas = value_options(exchange, exchange.get_positions()) if value_options else {}
            pairs = self._pairs(exchange)
            if option_deltas:
                covered = {orig for orig, _ in pairs}
                covered.update(getattr(d, "index_id", None) for d in exchange.get_instruments().values()
                               if getattr(d.instrument_type, "name", d.instrument_type) == "INDEX_FUTURE")
                busy = any(delta is None or group not in covered for group, delta in option_deltas.items())
            for orig, dual in pairs:
                option_delta = option_deltas.get(orig, 0.0)
                if option_delta is None:
                    continue
                imb = self._group_imbalance(exchange, orig, dual, option_delta)
                if imb == 0:
                    continue
                busy = True
                side = "ask" if imb > 0 else "bid"
                pos = exchange.get_positions()
                # close in whichever of X / X_DUAL has more room on that side, at most up to max_pos
                room = {h: self.max_pos + pos.get(h, 0) if side == "ask" else self.max_pos - pos.get(h, 0)
                        for h in (orig, dual)}
                h = max(room, key=room.get)
                vol = min(abs(imb), room[h])
                book = exchange.get_last_price_book(h)
                lv = (book.bids if side == "ask" else book.asks) if book else None
                if lv and vol > 0:
                    px = lv[0].price - self.slack if side == "ask" else lv[0].price + self.slack
                    ex.insert_order(h, price=round(px, 2), volume=vol, side=side, order_type="ioc")
            busy = self._close_index_group(exchange, option_deltas) or busy
            flatten = getattr(self.strategy, "shutdown_flatten_instruments", ())
            defs = exchange.get_instruments() if flatten else {}
            for inst in sorted(flatten):
                pos = exchange.get_positions().get(inst, 0)
                if not pos or inst not in defs:
                    continue
                busy = True
                now = _clock(exchange)
                if ex.rate_available() <= 0 or now < self._flatten_sent.get(inst, 0) + 200_000_000:
                    continue
                side = "ask" if pos > 0 else "bid"
                book = exchange.get_last_price_book(inst)
                if not book:
                    continue
                vol, price = 0, None
                for level in book.bids if side == "ask" else book.asks:
                    if price_limit_error(book, defs[inst], level.price):
                        break
                    vol += max(0, min(abs(pos) - vol, int(level.volume)))
                    price = level.price
                    if vol == abs(pos):
                        break
                if vol:
                    self._flatten_sent[inst] = now
                    ex.insert_order(inst, price=price, volume=vol, side=side, order_type="ioc")
        timed_out = _clock(exchange) - self._kill_started_ns > self.shutdown_timeout_ns
        if not busy or timed_out:
            self._log_fills(exchange)
            self._next_pnl_ns = 0          # force a final pnl snapshot
            self._pnl_check(exchange, _clock(exchange))
            self._event(exchange, "stopped", "timed out with work left" if busy else "clean")
            self._rate_flush()
            self.stopped = True
