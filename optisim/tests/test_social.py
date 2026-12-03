"""Guard's passive social media logger: full text (commas, newlines), receive + exchange time, no
duplicates when a fresh client repeats posts, and a failing poll never raises.

Run:  python -m optisim.tests.test_social
"""
import csv
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from optisim.live.guard import Guard


class Feed:
    def __init__(self):
        self.batches, self.fail = [], False

    def poll_new_social_media_feeds(self):
        if self.fail:
            raise RuntimeError("feed down")
        return self.batches.pop(0) if self.batches else []


def post(sec, text):
    return NS(timestamp=datetime(2026, 12, 3, 12, 0, sec, tzinfo=timezone.utc), post=text, meta_data="")


def main():
    d = tempfile.mkdtemp()
    g = Guard(NS(on_tick=lambda ex: None), log_dir=d)
    ex = Feed()
    a, b = post(1, 'ASML "beats", guidance up\nsecond line'), post(2, "index rebalance")
    ex.batches = [[a], [a, b]]              # the second poll repeats a (e.g. a fresh client after a reconnect)
    g._log_social(ex)
    g._log_social(ex)
    ex.fail = True
    g._log_social(ex)                        # must not raise
    g._log_social(NS())                      # exchange without the call: skipped
    rows = list(csv.DictReader(open(f"{d}/social.csv", newline="")))
    assert [r["post"] for r in rows] == [a.post, b.post], rows
    assert rows[0]["exch_utc"].startswith("2026-12-03 12:00:01") and int(rows[0]["recv_ns"]) > 0
    ev = list(csv.DictReader(open(f"{d}/events.csv", newline="")))
    assert any(e["event"] == "social_feed_error" for e in ev)
    print("PASS")


if __name__ == "__main__":
    main()
