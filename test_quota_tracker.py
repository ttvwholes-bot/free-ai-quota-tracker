"""Tests for quota_tracker.py. Run: python3 -m unittest -v test_quota_tracker"""

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import quota_tracker as qtm  # noqa: E402
from quota_tracker import QuotaTracker, ConfigError, validate_config  # noqa: E402

UTC = dt.timezone.utc


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += dt.timedelta(**kw)


def cfg(**providers):
    return {"providers": providers}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "sub", "state.json")
        self.clock = Clock(dt.datetime(2026, 12, 29, 12, 0, tzinfo=UTC))

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, config, clock=None):
        return QuotaTracker(self.state, config, clock=clock or self.clock)


class TestLimits(Base):
    def test_stops_at_daily_limit(self):
        qt = self.make(cfg(groq={"daily_limit": 3, "reset_utc": "00:00"}))
        self.assertEqual([qt.acquire("groq") for _ in range(5)], [True, True, True, False, False])
        self.assertFalse(qt.can_use("groq"))
        row = qt.status()[0]
        self.assertEqual((row["used"], row["remaining"], row["usable"]), (3, 0, False))

    def test_zero_limit_never_usable(self):
        qt = self.make(cfg(x={"daily_limit": 0}))
        self.assertFalse(qt.acquire("x"))

    def test_can_use_reserves_nothing(self):
        qt = self.make(cfg(groq={"daily_limit": 1}))
        for _ in range(5):
            self.assertTrue(qt.can_use("groq"))
        self.assertTrue(qt.acquire("groq"))

    def test_release_gives_call_back_and_never_goes_negative(self):
        qt = self.make(cfg(groq={"daily_limit": 1}))
        self.assertTrue(qt.acquire("groq"))
        qt.release("groq")
        self.assertTrue(qt.acquire("groq"))
        qt.release("groq")
        qt.release("groq")
        self.assertEqual(qt.status()[0]["used"], 0)

    def test_unknown_provider_raises(self):
        qt = self.make(cfg(groq={"daily_limit": 1}))
        with self.assertRaises(KeyError):
            qt.acquire("nope")


class TestReset(Base):
    def test_resets_at_configured_utc_time(self):
        self.clock.t = dt.datetime(2026, 12, 29, 7, 0, tzinfo=UTC)
        qt = self.make(cfg(gemini={"daily_limit": 2, "reset_utc": "08:00"}))
        self.assertTrue(qt.acquire("gemini"))
        self.assertTrue(qt.acquire("gemini"))
        self.assertFalse(qt.acquire("gemini"))
        self.assertEqual(qt.status()[0]["next_reset"], "2026-12-29T08:00:00+00:00")
        self.clock.t = dt.datetime(2026, 12, 29, 7, 59, 59, tzinfo=UTC)
        self.assertFalse(qt.acquire("gemini"))
        self.clock.t = dt.datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC)
        self.assertTrue(qt.acquire("gemini"))
        self.assertEqual(qt.status()[0]["next_reset"], "2026-12-30T08:00:00+00:00")

    def test_each_provider_has_its_own_reset(self):
        self.clock.t = dt.datetime(2026, 12, 29, 23, 30, tzinfo=UTC)
        qt = self.make(cfg(groq={"daily_limit": 1, "reset_utc": "00:00"},
                           gemini={"daily_limit": 1, "reset_utc": "08:00"}))
        self.assertTrue(qt.acquire("groq"))
        self.assertTrue(qt.acquire("gemini"))
        self.clock.t = dt.datetime(2026, 12, 30, 0, 1, tzinfo=UTC)
        self.assertTrue(qt.can_use("groq"))
        self.assertFalse(qt.can_use("gemini"))
        self.clock.t = dt.datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
        self.assertTrue(qt.can_use("gemini"))

    def test_skipped_days_still_reset(self):
        qt = self.make(cfg(groq={"daily_limit": 1}))
        self.assertTrue(qt.acquire("groq"))
        self.clock.advance(days=5)
        self.assertTrue(qt.acquire("groq"))

    def test_non_utc_clock_is_handled(self):
        est = dt.timezone(dt.timedelta(hours=-5))
        self.clock.t = dt.datetime(2026, 12, 29, 2, 0, tzinfo=est)  # 07:00 UTC
        qt = self.make(cfg(gemini={"daily_limit": 1, "reset_utc": "08:00"}))
        self.assertTrue(qt.acquire("gemini"))
        self.clock.t = dt.datetime(2026, 12, 29, 3, 0, tzinfo=est)  # 08:00 UTC
        self.assertTrue(qt.acquire("gemini"))


class TestBlocks(Base):
    def test_mark_exhausted_blocks_until_reset_even_with_calls_left(self):
        qt = self.make(cfg(groq={"daily_limit": 100, "reset_utc": "00:00"}))
        qt.mark_exhausted("groq")
        self.assertFalse(qt.acquire("groq"))
        row = qt.status()[0]
        self.assertEqual(row["block_reason"], "exhausted")
        self.assertEqual(row["blocked_until"], "2026-12-30T00:00:00+00:00")
        self.clock.t = dt.datetime(2026, 12, 30, 0, 0, tzinfo=UTC)
        self.assertTrue(qt.acquire("groq"))
        self.assertIsNone(qt.status()[0]["block_reason"])

    def test_rate_limit_cooldown_then_usable(self):
        qt = self.make(cfg(groq={"daily_limit": 100}))
        qt.mark_rate_limited("groq", 30)
        self.assertFalse(qt.can_use("groq"))
        self.clock.advance(seconds=29)
        self.assertFalse(qt.can_use("groq"))
        self.clock.advance(seconds=1)
        self.assertTrue(qt.can_use("groq"))

    def test_rate_limit_never_shortens_exhausted_block(self):
        qt = self.make(cfg(groq={"daily_limit": 100}))
        qt.mark_exhausted("groq")
        qt.mark_rate_limited("groq", 5)
        self.clock.advance(seconds=10)
        self.assertFalse(qt.can_use("groq"))
        self.assertEqual(qt.status()[0]["block_reason"], "exhausted")

    def test_record_429_short_vs_long(self):
        qt = self.make(cfg(a={"daily_limit": 10}, b={"daily_limit": 10}, c={"daily_limit": 10}))
        self.assertEqual(qt.record_429("a", retry_after_seconds=20), "rate_limited")
        self.assertEqual(qt.record_429("b"), "exhausted")
        self.assertEqual(qt.record_429("c", retry_after_seconds=7200), "exhausted")
        rows = {r["provider"]: r for r in qt.status()}
        self.assertEqual(rows["b"]["blocked_until"], "2026-12-30T00:00:00+00:00")
        self.assertEqual(rows["c"]["blocked_until"], "2026-12-29T14:00:00+00:00")
        self.clock.advance(seconds=21)
        self.assertTrue(qt.can_use("a"))
        self.assertFalse(qt.can_use("b"))


class TestPick(Base):
    def test_pick_skips_exhausted_and_blocked_in_order(self):
        qt = self.make(cfg(groq={"daily_limit": 1}, openrouter={"daily_limit": 1}, gemini={"daily_limit": 2}))
        qt.mark_rate_limited("groq", 60)
        self.assertEqual(qt.pick(["groq", "openrouter", "gemini"]), "openrouter")
        self.assertEqual(qt.pick(["groq", "openrouter", "gemini"]), "gemini")
        self.assertEqual(qt.pick(["groq", "openrouter", "gemini"]), "gemini")
        self.assertIsNone(qt.pick(["groq", "openrouter", "gemini"]))
        self.clock.advance(seconds=60)
        self.assertEqual(qt.pick(), "groq")  # default order = config order

    def test_pick_counts_the_call(self):
        qt = self.make(cfg(groq={"daily_limit": 5}))
        qt.pick()
        self.assertEqual(qt.status()[0]["used"], 1)


class TestPersistence(Base):
    def test_state_survives_new_instance(self):
        c = cfg(groq={"daily_limit": 2})
        self.make(c).acquire("groq")
        self.make(c).mark_rate_limited("groq", 100)
        qt = self.make(c)
        row = qt.status()[0]
        self.assertEqual(row["used"], 1)
        self.assertEqual(row["block_reason"], "rate_limited")
        with open(self.state) as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["providers"]["groq"]["used"], 1)
        self.assertEqual(on_disk["version"], 1)

    def test_corrupt_state_set_aside_and_restarted(self):
        os.makedirs(os.path.dirname(self.state), exist_ok=True)
        with open(self.state, "w") as f:
            f.write("{not json")
        qt = self.make(cfg(groq={"daily_limit": 2}))
        self.assertTrue(qt.acquire("groq"))
        self.assertEqual(len(qt.warnings), 1)
        aside = [n for n in os.listdir(os.path.dirname(self.state)) if ".corrupt-" in n]
        self.assertEqual(len(aside), 1)

    def test_no_temp_files_left_behind(self):
        qt = self.make(cfg(groq={"daily_limit": 50}))
        for _ in range(20):
            qt.acquire("groq")
        left = [n for n in os.listdir(os.path.dirname(self.state)) if n.endswith(".tmp")]
        self.assertEqual(left, [])

    def test_provider_added_to_config_later(self):
        self.make(cfg(groq={"daily_limit": 2})).acquire("groq")
        qt = self.make(cfg(groq={"daily_limit": 2}, gemini={"daily_limit": 3}))
        rows = {r["provider"]: r for r in qt.status()}
        self.assertEqual(rows["groq"]["used"], 1)
        self.assertEqual(rows["gemini"]["used"], 0)

    def test_lowering_limit_takes_effect(self):
        self.make(cfg(groq={"daily_limit": 10})).acquire("groq")
        self.make(cfg(groq={"daily_limit": 10})).acquire("groq")
        self.assertFalse(self.make(cfg(groq={"daily_limit": 2})).acquire("groq"))


class TestConcurrency(Base):
    def test_threads_never_exceed_limit(self):
        qt = QuotaTracker(self.state, cfg(groq={"daily_limit": 25}))  # real clock
        results = []
        lock = threading.Lock()

        def worker():
            ok = qt.acquire("groq")
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(60)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 25)
        self.assertEqual(qt.status()[0]["used"], 25)

    @unittest.skipIf(qtm.fcntl is None, "cross-process lock needs fcntl (Linux/macOS)")
    def test_processes_never_exceed_limit(self):
        os.makedirs(os.path.dirname(self.state), exist_ok=True)
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "from quota_tracker import QuotaTracker\n"
            "qt = QuotaTracker(%r, {'providers': {'groq': {'daily_limit': 50}}})\n"
            "print(sum(qt.acquire('groq') for _ in range(25)))\n" % (HERE, self.state)
        )
        procs = [subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True)
                 for _ in range(4)]
        got = sum(int(p.communicate(timeout=60)[0].strip()) for p in procs)
        self.assertEqual(got, 50)


class TestConfig(unittest.TestCase):
    def test_defaults_are_valid(self):
        c = validate_config(qtm.DEFAULT_CONFIG)
        self.assertEqual(c["providers"]["groq"]["daily_limit"], 100)
        self.assertEqual(c["providers"]["openrouter"]["daily_limit"], 50)
        self.assertEqual(c["providers"]["gemini"]["daily_limit"], 500)

    def test_bad_configs_rejected(self):
        bad = [
            None, {}, {"providers": {}},
            cfg(x={"daily_limit": -1}),
            cfg(x={"daily_limit": "100"}),
            cfg(x={"daily_limit": True}),
            cfg(x={"daily_limit": 5, "reset_utc": "24:00"}),
            cfg(x={"daily_limit": 5, "reset_utc": "8am"}),
            {"providers": {"x": {"daily_limit": 1}}, "short_cooldown_max_seconds": -5},
        ]
        for c in bad:
            with self.assertRaises(ConfigError, msg=repr(c)):
                validate_config(c)

    def test_reset_time_normalized(self):
        c = validate_config(cfg(x={"daily_limit": 1, "reset_utc": "7:5"}))
        self.assertEqual(c["providers"]["x"]["reset_utc"], "07:05")

    def test_example_config_file_loads(self):
        c = qtm.load_config(os.path.join(HERE, "providers.example.json"))
        self.assertEqual(set(c["providers"]), {"groq", "openrouter", "gemini"})


class TestCli(Base):
    def test_status_command_runs(self):
        out = subprocess.run(
            [sys.executable, "-I", os.path.join(HERE, "quota_tracker.py"), "--state", self.state, "status"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        for name in ("groq", "openrouter", "gemini"):
            self.assertIn(name, out.stdout)


if __name__ == "__main__":
    unittest.main()
