"""Probe Optibook's cross-stock risk weights using deliberate breaches.

Run on the account's live host, with other strategies stopped:
    python probe_limits.py --live

This cancels orders, flattens the account, and may incur forced-cut costs.
Each run saves and packages its logs, including when a trial fails.
"""

import argparse
import csv
import json
import logging
import math
import queue
import re
import statistics
import tarfile
import time
from pathlib import Path

from optisim.live.flatten import close_price
from optisim.live.guard import Guard, SafeExchange


STOCKS = ("MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA")
ROOT = Path(__file__).resolve().parent
LIMIT_ROW = re.compile(r"instrument=(\S+) limit_name=delta limit_value=[^,]+, your_value=(\S+)")
RUN_SECONDS = 295
CLEANUP_SECONDS = 20


class Notifications(logging.Handler):
    def __init__(self):
        super().__init__()
        self.pending = queue.SimpleQueue()

    def emit(self, record):
        message = record.getMessage()
        if "Notification [" in message:
            self.pending.put((time.time_ns(), message))


class Probe:
    def __init__(self, exchange, inbox, path, deadline):
        self.exchange = exchange
        self.inbox = inbox
        self.guard = Guard(None, max_pos=100, max_actions_per_s=5, max_disconnects=1, log_dir=str(path))
        self.safe = SafeExchange(exchange, self.guard)
        self.defs = exchange.get_instruments()
        self.stocks = sorted(set(STOCKS) | {
            name for name, definition in self.defs.items()
            if getattr(definition.instrument_type, "name", definition.instrument_type) == "STOCK"
        })
        self.deadline = deadline - CLEANUP_SECONDS
        self.path = path
        self.latest = None
        self.messages = []
        self.deferred = []
        self.observations = []
        self.trial = None
        self.sample()

    def record(self, name, data):
        with (self.path / name).open("a", encoding="utf-8") as file:
            file.write(json.dumps(data, allow_nan=False) + "\n")

    def sample(self):
        stamp = time.time_ns()
        positions = dict(self.exchange.get_positions())
        mids = {}
        for stock in self.stocks:
            book = self.exchange.get_last_price_book(stock)
            mids[stock] = ((book.bids[0].price + book.asks[0].price) / 2
                           if book and book.bids and book.asks else None)
        snapshot = {"time_ns": stamp, "positions": positions, "mids": mids}
        pending, self.deferred = self.deferred, []
        while True:
            try:
                received, message = self.inbox.pending.get_nowait()
            except queue.Empty:
                break
            pending.append((received, message, self.trial))
        for received, message, trial in pending:
            if received <= stamp:
                self.save_notification(received, message, trial, snapshot)
            else:
                self.deferred.append((received, message, trial))
        self.latest = snapshot
        return snapshot

    def save_notification(self, received, message, trial, after):
        entry = {"time_ns": received, "trial": trial, "message": message,
                 "before_observed": self.latest, "after_observed": after}
        self.messages.append(entry)
        self.record("notifications.jsonl", entry)

    def save_remaining_notifications(self):
        for received, message, trial in self.deferred:
            self.save_notification(received, message, trial, None)
        while True:
            try:
                received, message = self.inbox.pending.get_nowait()
            except queue.Empty:
                return
            self.save_notification(received, message, self.trial, None)

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.check_deadline()
            self.sample()
            time.sleep(min(0.02, max(0, end - time.monotonic())))
        return self.sample()

    def check_deadline(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("probe action deadline reached")
        if not self.exchange.is_connected():
            raise RuntimeError("exchange disconnected")

    def action_slot(self):
        self.check_deadline()
        while self.safe.rate_available() <= 0:
            self.wait(0.025)
        return self.sample()

    def order(self, stock, target):
        before = self.action_slot()
        delta = target - before["positions"].get(stock, 0)
        if not delta:
            return before, None, 0, None
        if stock in self.stocks:
            self.exchange.poll_new_trades(stock)
        side = "bid" if delta > 0 else "ask"
        book = self.exchange.get_last_price_book(stock)
        levels = (book.asks if side == "bid" else book.bids) if book else []
        if not levels:
            return before, None, 0, None
        price = close_price(levels[0].price, side, 0.05, self.defs[stock])
        sent_at = time.time_ns()
        response = self.safe.insert_order(stock, price=price, volume=abs(delta), side=side, order_type="ioc")
        if not response.success:
            raise RuntimeError(f"{stock} IOC refused: {response.error_reason}")
        return before, response.order_id, delta, sent_at

    def move(self, stock, target):
        for _ in range(5):
            if self.sample()["positions"].get(stock, 0) == target:
                return
            self.order(stock, target)
            self.wait(0.20)
        if self.sample()["positions"].get(stock, 0) != target:
            raise RuntimeError(f"{stock} did not reach {target} shares")

    def flatten(self):
        for instrument in self.defs:
            for oid in self.exchange.get_outstanding_orders(instrument):
                self.action_slot()
                response = self.safe.delete_order(instrument, order_id=oid)
                if not response.success and oid in self.exchange.get_outstanding_orders(instrument):
                    raise RuntimeError(f"could not cancel {instrument} order {oid}")
        for _ in range(3):
            positions = self.sample()["positions"]
            if not any(positions.values()):
                return
            for instrument, position in positions.items():
                if position:
                    self.move(instrument, 0)
        if any(self.sample()["positions"].values()):
            raise RuntimeError("account did not flatten")

    def measure(self, a, b, target):
        self.move(a, 95)
        self.trial = {"a": a, "b": b, "target_b": target}
        try:
            before, oid, requested, sent_at = self.order(b, target)
            after = self.wait(2)
            trades = [t for t in self.exchange.poll_new_trades(b) if t.order_id == oid]
            fill = sum(t.volume if t.side == "bid" else -t.volume for t in trades)
            entries = [entry for entry in self.messages if entry["trial"] is self.trial
                       and sent_at is not None and entry["time_ns"] >= sent_at
                       and list(risk_rows(entry["message"]))]
            self.record("trials.jsonl", {**self.trial, "before_order": before, "after_wait": after,
                                         "signed_fill": fill, "fills": len(trades), "order_id": oid,
                                         "order_sent_ns": sent_at, "risk_notifications": len(entries)})
            pre = before["positions"]
            isolated = pre.get(a) == 95 and not any(p for name, p in pre.items() if name != a)
            # A single execution gives the pre-cut position without ambiguity
            # about which fill triggered the check.
            if isolated and oid is not None and len(trades) == 1 and fill == requested == target and len(entries) == 1:
                message = entries[0]["message"]
                for stock, value in risk_rows(message):
                    if stock not in (a, b):
                        continue
                    other, own, cross = (b, 95, fill) if stock == a else (a, fill, 95)
                    mids = (entries[0]["before_observed"] or before)["mids"]
                    ratio = mids[other] / mids[stock] if mids.get(other) and mids.get(stock) else None
                    observation = {"stock": stock, "other": other, "weight": (value - own) / cross,
                                   "price_ratio": ratio, "time_ns": entries[0]["time_ns"]}
                    self.observations.append(observation)
                    self.record("observations.jsonl", observation)
        finally:
            self.trial = None
        self.move(b, 0)

    def run(self):
        self.wait(1)
        self.flatten()
        for a in STOCKS:
            self.move(a, 95)
            for b in STOCKS:
                if a != b:
                    self.measure(a, b, 95)
                    self.measure(a, b, -95)
            self.move(a, 0)


def risk_rows(message):
    section = None
    for line in message.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        match = LIMIT_ROW.fullmatch(line)
        if section == "per_underlying_hedged" and match:
            yield match[1], float(match[2])


def fits(rows):
    # Compare both models on exactly the same observations and require a varying
    # price ratio to distinguish the two within a pair.
    points = [(row["price_ratio"], row["weight"]) for row in rows if row["price_ratio"] is not None]
    if not points:
        return {"samples": 0}
    fixed = statistics.mean(y for x, y in points)
    scale = sum(x * y for x, y in points) / sum(x * x for x, y in points)
    return {"samples": len(points), "fixed_beta": fixed, "price_ratio_constant": scale,
            "fixed_rmse": math.sqrt(statistics.mean((y - fixed) ** 2 for x, y in points)),
            "price_ratio_rmse": math.sqrt(statistics.mean((y - scale * x) ** 2 for x, y in points)),
            "price_ratio_span": max(x for x, y in points) - min(x for x, y in points)}


def report(path, observations, status):
    groups = {(a, b): [r for r in observations if (r["stock"], r["other"]) == (a, b)]
              for a in STOCKS for b in STOCKS if a != b}
    with (path / "weights.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["stock", *STOCKS])
        for a in STOCKS:
            writer.writerow([a, *(1 if a == b else statistics.mean(r["weight"] for r in groups[a, b])
                                  if groups[a, b] else "" for b in STOCKS)])
    result = {"status": status, "observed_pairs": sum(bool(rows) for rows in groups.values()),
              "total_pairs": len(groups),
              "pair_fits": {f"{a}/{b}": fits(rows) for (a, b), rows in groups.items()},
              "interpretation": "Blank means no identified weight. Fits use breach observations only. "
                                "A zero ratio span cannot distinguish the models within a pair."}
    (path / "fit.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="execute the deliberate live risk probe")
    parser.parse_args()
    from optibook.synchronous_client import Exchange

    path = ROOT / "logs_probe"
    archive = ROOT / "logs_probe.tar.gz"
    if archive.exists():
        parser.error(f"archive already exists: {archive}")
    path.mkdir()
    deadline = time.monotonic() + RUN_SECONDS
    inbox = Notifications()
    logger = logging.getLogger("optibook")
    logger.setLevel(logging.INFO)
    logger.addHandler(inbox)
    exchange, probe, status = None, None, "failed to initialize"
    try:
        exchange = Exchange()
        exchange.connect()
        probe = Probe(exchange, inbox, path, deadline)
        probe.run()
        status = "completed"
    except BaseException as exc:
        status = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            if probe is not None:
                if exchange.is_connected():
                    probe.deadline = deadline
                    probe.flatten()
                    probe.wait(0.1)
                else:
                    status += "; disconnected before cleanup, positions unverified"
        except Exception as exc:
            status += f"; cleanup failed: {exc}"
            raise
        finally:
            logger.removeHandler(inbox)
            if probe is not None:
                probe.save_remaining_notifications()
            else:
                while not inbox.pending.empty():
                    received, message = inbox.pending.get_nowait()
                    with (path / "notifications.jsonl").open("a", encoding="utf-8") as file:
                        file.write(json.dumps({"time_ns": received, "message": message}) + "\n")
            report(path, probe.observations if probe else [], status)
            with tarfile.open(archive, "x:gz") as bundle:
                bundle.add(path, arcname=path.name)


if __name__ == "__main__":
    main()
