"""
Run in the Optibook devenv terminal:
    python pull_data.py            # last 14 days
    python pull_data.py 3          # last 3 days
Then:
    cd /home/workspace && tar czf dump.tar.gz optibook_dump
and download dump.tar.gz (right-click -> Download...).

v2: downloads day by day, survives errors and rate limits, copies the raw
parquet cache files instead of re-loading them, and always writes log.txt.
"""
import os, sys, time, shutil, statistics, logging, traceback
from datetime import datetime, timedelta, timezone

import optibook
from optibook.historical_data_loader import HistoricalDataLoader

logging.getLogger("client").setLevel("ERROR")

DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 14
OUT = "/home/workspace/optibook_dump"
os.makedirs(f"{OUT}/data", exist_ok=True)
LOG = open(f"{OUT}/log.txt", "w")


def log(msg):
    print(msg)
    LOG.write(msg + "\n")
    LOG.flush()


# 1) library source, so the sim mirrors the real API
shutil.copytree(os.path.dirname(optibook.__file__), f"{OUT}/optibook_src", dirs_exist_ok=True)

# 2) historical data, one day at a time per feed
try:
    loader = HistoricalDataLoader()
    log(f"API: {loader.base_url}   cache: {loader.data_dir}")
    try:
        log(f"counterparty data window: {loader.get_counterparty_data_window()}")
    except Exception as e:
        log(f"counterparty data window: lookup failed {e!r}")

    end = datetime.now(timezone.utc)
    day = end - timedelta(days=DAYS)
    while day < end:
        nxt = min(day + timedelta(days=1), end)
        for feed in ["trades", "orders", "pricebooks"]:
            for attempt in range(4):
                try:
                    paths = loader._download_endpoint(feed, day, nxt, show_progress=False)
                    log(f"{day:%Y-%m-%d} {feed:10s} {len(paths)} file(s)")
                    break
                except Exception as e:
                    msg = repr(e)
                    log(f"{day:%Y-%m-%d} {feed:10s} attempt {attempt + 1} failed: {msg[:300]}")
                    if "Rate limit" in msg or "429" in msg:
                        time.sleep(15 * (attempt + 1))
                    else:
                        break
            time.sleep(1)
        day = nxt

    n = 0
    if loader.data_dir.exists():
        for p in loader.data_dir.glob("*.parquet"):
            shutil.copy2(p, f"{OUT}/data/{p.name}")
            n += 1
    log(f"copied {n} parquet file(s) into {OUT}/data")
except Exception:
    log("DATA DOWNLOAD CRASHED:\n" + traceback.format_exc())

# 3) latency probe (read-only calls, no orders)
try:
    from optibook.synchronous_client import Exchange
    ex = Exchange()
    ex.connect()
    time.sleep(1)
    iid = "ASML"
    for label, call in [("get_last_price_book", lambda: ex.get_last_price_book(iid)),
                        ("get_outstanding_orders", lambda: ex.get_outstanding_orders(iid)),
                        ("get_positions", lambda: ex.get_positions()),
                        ("poll_new_trades", lambda: ex.poll_new_trades(iid))]:
        ts = []
        for _ in range(200):
            t0 = time.perf_counter(); call(); ts.append((time.perf_counter() - t0) * 1e6)
        ts.sort()
        log(f"{label:24s} median {statistics.median(ts):9.1f} us   p95 {ts[189]:9.1f} us   max {ts[-1]:9.1f} us")
    stamps, t0 = set(), time.perf_counter()
    while time.perf_counter() - t0 < 10:
        b = ex.get_last_price_book(iid)
        stamps.add(getattr(b, "timestamp", None))
    log(f"distinct {iid} book timestamps in 10s: {len(stamps)}")
except Exception:
    log("LATENCY PROBE CRASHED:\n" + traceback.format_exc())

log(f"\nDone. Now run:  cd /home/workspace && tar czf dump.tar.gz optibook_dump")
