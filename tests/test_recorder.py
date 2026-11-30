import gzip
import tempfile
import unittest
from pathlib import Path

from polymarket_bot.recorder import Recorder


class TestRecorder(unittest.TestCase):
    def test_streams_dedupe_and_append(self):
        root = Path(tempfile.mkdtemp()) / "live"
        r = Recorder(root)
        now = 1_800_000_000.0
        r.on_indexes({"history": {"btc": [{"ts": 1, "close": 10.0}, {"ts": 2, "close": 11.0}]},
                      "spot": {"btc": [{"ts": 2, "close": 11.5}]}})
        r.on_indexes({"history": {"btc": [{"ts": 2, "close": 11.0}, {"ts": 3, "close": 12.0}]}})  # overlap
        r.on_books({"books": {"s1": {"polled_ts": now, "up_ask": 0.6, "down_ask": 0.42,
                                     "bids": [{"price": 0.58, "qty": 100}], "offers": []}}})
        r.on_books({"books": {"s1": {"polled_ts": now, "up_ask": 0.6}}})                       # same snapshot
        sig = {"market_slug": "s1", "side": "up", "asset": "btc", "horizon": "1h", "model_prob": 0.7,
               "passed": False, "reasons": ["edge, low"]}
        r.on_signals({"signals": [sig]}, now)
        r.on_signals({"signals": [sig]}, now + 1)                                              # throttled
        r.on_markets({"markets": [{"slug": "s1", "asset": "btc", "price_to_beat": None}]}, now)
        r.on_markets({"markets": [{"slug": "s1", "asset": "btc", "price_to_beat": 100.0}]}, now)
        n = r.w.flush(now)
        r.on_indexes({"history": {"btc": [{"ts": 4, "close": 13.0}]}})
        n += r.w.flush(now)
        self.assertEqual(n, 3 + 1 + 1 + 1 + 2 + 1)
        day = next(root.iterdir())
        idx = gzip.open(day / "index_1s.csv.gz", "rt").read().splitlines()
        self.assertEqual(idx, ["ts,asset,close", "1,btc,10.0", "2,btc,11.0", "3,btc,12.0", "4,btc,13.0"])
        sigs = gzip.open(day / "signals.csv.gz", "rt").read().splitlines()
        self.assertEqual(len(sigs), 2)
        self.assertIn('"edge, low"', sigs[1])
        books = gzip.open(day / "books.csv.gz", "rt").read().splitlines()
        self.assertIn("0.58:100", books[1])


class TestRecompress(unittest.TestCase):
    def test_recompress_keeps_content(self):
        from polymarket_bot.recorder import recompress_day
        root = Path(tempfile.mkdtemp()) / "live"
        r = Recorder(root)
        for i in range(5):
            r.on_indexes({"history": {"eth": [{"ts": i + 1, "close": 1.0 + i}]}})
            r.w.flush(1_800_000_000.0)
        day = next(root.iterdir())
        before = gzip.open(day / "index_1s.csv.gz", "rt").read()
        recompress_day(day)
        self.assertEqual(gzip.open(day / "index_1s.csv.gz", "rt").read(), before)


class TestHeartbeatRace(unittest.TestCase):
    def test_touch_never_rewrites_older_seq(self):
        import threading
        from polymarket_bot.runtime.bus import Bus
        bus = Bus(Path(tempfile.mkdtemp()))
        bus.beat("x")
        stop = threading.Event()

        def toucher():
            while not stop.is_set():
                bus.touch("x")
        t = threading.Thread(target=toucher)
        t.start()
        last = 0
        for _ in range(300):
            bus.beat("x")
            seq = bus.read_heartbeat("x").seq
            self.assertGreaterEqual(seq, last)
            last = seq
        stop.set()
        t.join()


if __name__ == "__main__":
    unittest.main()
