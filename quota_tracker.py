#!/usr/bin/env python3
"""Daily quota tracker for a router that spreads calls across free AI API tiers.

Stdlib only. Keeps one JSON state file with how many calls each provider has
used in its current daily window, and whether it is blocked (daily quota hit,
or a short rate-limit cooldown). The router asks this tracker before every
call, so a provider that is out of calls is skipped until its reset time
instead of being retried.

Safe across threads (one lock per tracker) and across processes on Linux
(an flock on "<state>.lock"). Writes are atomic (temp file + os.replace).

Typical use in a router:

    qt = QuotaTracker("/var/lib/hub/quota_state.json", load_config("providers.json"))
    name = qt.pick(["groq", "gemini", "openrouter"])   # reserves one call
    if name is None:
        ...  # every provider is out; wait or fall back to local Ollama
    status, retry_after = call_provider(name, ...)
    if status == 429:
        qt.record_429(name, retry_after_seconds=retry_after)
    elif call_never_left_the_box:
        qt.release(name)                               # give the reserved call back

This file holds no keys and makes no network calls.
"""

import argparse
import contextlib
import datetime as dt
import json
import os
import sys
import tempfile
import threading

try:  # Linux/macOS: cross-process lock. Windows: thread lock only.
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover
    fcntl = None

UTC = dt.timezone.utc
STATE_VERSION = 1

# Example starting figures only. Check each provider's own
# limits page before relying on them; reset times are in UTC.
DEFAULT_CONFIG = {
    "providers": {
        "groq": {"daily_limit": 100, "reset_utc": "00:00"},
        "openrouter": {"daily_limit": 50, "reset_utc": "00:00"},
        # Gemini free tier resets at midnight Pacific: 08:00 UTC in winter
        # (PST), 07:00 UTC in summer (PDT). Change this line at the clock change.
        "gemini": {"daily_limit": 500, "reset_utc": "08:00"},
    },
    # A 429 whose Retry-After is shorter than this is a short cooldown;
    # longer, or none at all, means the daily quota is gone until reset.
    "short_cooldown_max_seconds": 3600,
}


class ConfigError(ValueError):
    pass


def _parse_hhmm(text):
    try:
        hh, mm = str(text).split(":")
        h, m = int(hh), int(mm)
    except Exception:
        raise ConfigError("reset_utc must look like 'HH:MM', got %r" % (text,))
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ConfigError("reset_utc out of range: %r" % (text,))
    return h, m


def validate_config(config):
    """Return a cleaned copy of the config, or raise ConfigError."""
    if not isinstance(config, dict) or not isinstance(config.get("providers"), dict):
        raise ConfigError("config needs a 'providers' object")
    if not config["providers"]:
        raise ConfigError("config has no providers")
    clean = {"providers": {}, "short_cooldown_max_seconds": DEFAULT_CONFIG["short_cooldown_max_seconds"]}
    if "short_cooldown_max_seconds" in config:
        v = config["short_cooldown_max_seconds"]
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
            raise ConfigError("short_cooldown_max_seconds must be a number >= 0")
        clean["short_cooldown_max_seconds"] = v
    for name, p in config["providers"].items():
        if not isinstance(name, str) or not name:
            raise ConfigError("provider names must be non-empty strings")
        if not isinstance(p, dict):
            raise ConfigError("provider %r must be an object" % name)
        limit = p.get("daily_limit")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ConfigError("provider %r needs an integer daily_limit >= 0" % name)
        h, m = _parse_hhmm(p.get("reset_utc", "00:00"))
        clean["providers"][name] = {"daily_limit": limit, "reset_utc": "%02d:%02d" % (h, m)}
    return clean


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return validate_config(json.load(f))


def _iso(t):
    return t.astimezone(UTC).isoformat() if t else None


def _from_iso(s):
    if not s:
        return None
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.astimezone(UTC)


def window_start(now, reset_utc):
    """Start of the daily window that contains `now` (the last reset at or before now)."""
    h, m = _parse_hhmm(reset_utc)
    now = now.astimezone(UTC)
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if start > now:
        start -= dt.timedelta(days=1)
    return start


def next_reset(now, reset_utc):
    return window_start(now, reset_utc) + dt.timedelta(days=1)


def _utcnow():
    return dt.datetime.now(UTC)


class QuotaTracker:
    def __init__(self, state_path, config=None, clock=None):
        self.state_path = os.path.abspath(state_path)
        self.config = validate_config(config if config is not None else DEFAULT_CONFIG)
        self.clock = clock or _utcnow
        self._lock = threading.RLock()
        self.warnings = []  # e.g. a corrupt state file that was set aside
        d = os.path.dirname(self.state_path)
        if d:
            os.makedirs(d, exist_ok=True)

    # ---- locking and storage -------------------------------------------------

    @contextlib.contextmanager
    def _locked(self):
        with self._lock:
            if fcntl is None:
                yield
                return
            with open(self.state_path + ".lock", "a+") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _load(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict) or not isinstance(state.get("providers"), dict):
                raise ValueError("bad shape")
            return state
        except FileNotFoundError:
            return {"version": STATE_VERSION, "providers": {}}
        except (ValueError, OSError):
            stamp = self.clock().strftime("%Y%m%dT%H%M%SZ")
            bad = "%s.corrupt-%s" % (self.state_path, stamp)
            with contextlib.suppress(OSError):
                os.replace(self.state_path, bad)
            self.warnings.append("state file was unreadable; moved to %s and started fresh" % bad)
            return {"version": STATE_VERSION, "providers": {}}

    def _save(self, state):
        state["version"] = STATE_VERSION
        d = os.path.dirname(self.state_path) or "."
        fd, tmp = tempfile.mkstemp(prefix=".quota-", suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    # ---- per-provider record ---------------------------------------------------

    def _cfg(self, name):
        try:
            return self.config["providers"][name]
        except KeyError:
            raise KeyError("unknown provider %r (known: %s)" % (name, ", ".join(self.config["providers"])))

    def _rec(self, state, name, now):
        """Get the provider's record, rolled over to the current window."""
        cfg = self._cfg(name)
        ws = window_start(now, cfg["reset_utc"])
        rec = state["providers"].get(name)
        if not isinstance(rec, dict):
            rec = {}
        stored_ws = None
        with contextlib.suppress(Exception):
            stored_ws = _from_iso(rec.get("window_start"))
        if stored_ws is None or stored_ws < ws:
            rec["used"] = 0
            rec["window_start"] = _iso(ws)
        if not isinstance(rec.get("used"), int) or rec["used"] < 0:
            rec["used"] = 0
        bu = None
        with contextlib.suppress(Exception):
            bu = _from_iso(rec.get("blocked_until"))
        if bu is None or bu <= now:
            rec["blocked_until"] = None
            rec["block_reason"] = None
        state["providers"][name] = rec
        return rec

    def _usable(self, rec, name):
        return rec["blocked_until"] is None and rec["used"] < self._cfg(name)["daily_limit"]

    # ---- public API ------------------------------------------------------------

    @property
    def providers(self):
        return list(self.config["providers"])

    def can_use(self, name):
        """True if a call to this provider would be allowed now (reserves nothing)."""
        with self._locked():
            now = self.clock()
            state = self._load()
            return self._usable(self._rec(state, name, now), name)

    def acquire(self, name):
        """Reserve one call. Returns True and counts it, or False if out/blocked."""
        with self._locked():
            now = self.clock()
            state = self._load()
            rec = self._rec(state, name, now)
            ok = self._usable(rec, name)
            if ok:
                rec["used"] += 1
                rec["last_used"] = _iso(now)
            self._save(state)
            return ok

    def release(self, name):
        """Give back one reserved call that never reached the provider."""
        with self._locked():
            now = self.clock()
            state = self._load()
            rec = self._rec(state, name, now)
            rec["used"] = max(0, rec["used"] - 1)
            self._save(state)

    def pick(self, order=None):
        """Reserve a call on the first usable provider in `order`; None if all are out."""
        names = list(order) if order is not None else self.providers
        with self._locked():
            now = self.clock()
            state = self._load()
            chosen = None
            for name in names:
                rec = self._rec(state, name, now)
                if self._usable(rec, name):
                    rec["used"] += 1
                    rec["last_used"] = _iso(now)
                    chosen = name
                    break
            self._save(state)
            return chosen

    def mark_exhausted(self, name, until=None):
        """The provider says the daily quota is gone: block it until `until` or its reset."""
        with self._locked():
            now = self.clock()
            state = self._load()
            rec = self._rec(state, name, now)
            reset_at = next_reset(now, self._cfg(name)["reset_utc"])
            rec["blocked_until"] = _iso(until.astimezone(UTC) if until else reset_at)
            rec["block_reason"] = "exhausted"
            self._save(state)

    def mark_rate_limited(self, name, retry_after_seconds):
        """Short cooldown (per-minute limit). Never shortens an existing block."""
        with self._locked():
            now = self.clock()
            state = self._load()
            rec = self._rec(state, name, now)
            until = now + dt.timedelta(seconds=max(0, float(retry_after_seconds)))
            cur = _from_iso(rec.get("blocked_until"))
            if cur is None or until > cur:
                rec["blocked_until"] = _iso(until)
                rec["block_reason"] = "rate_limited"
            self._save(state)

    def record_429(self, name, retry_after_seconds=None):
        """Handle an HTTP 429: short Retry-After -> cooldown; none or long -> out until reset.

        Returns "rate_limited" or "exhausted" so the router can log it.
        """
        limit = self.config["short_cooldown_max_seconds"]
        if retry_after_seconds is not None and float(retry_after_seconds) <= limit:
            self.mark_rate_limited(name, retry_after_seconds)
            return "rate_limited"
        until = None
        if retry_after_seconds is not None:
            until = self.clock() + dt.timedelta(seconds=float(retry_after_seconds))
        self.mark_exhausted(name, until=until)
        return "exhausted"

    def status(self):
        """One row per provider: used, limit, remaining, next reset, block."""
        with self._locked():
            now = self.clock()
            state = self._load()
            rows = []
            for name, cfg in self.config["providers"].items():
                rec = self._rec(state, name, now)
                rows.append({
                    "provider": name,
                    "used": rec["used"],
                    "daily_limit": cfg["daily_limit"],
                    "remaining": max(0, cfg["daily_limit"] - rec["used"]),
                    "reset_utc": cfg["reset_utc"],
                    "next_reset": _iso(next_reset(now, cfg["reset_utc"])),
                    "blocked_until": rec["blocked_until"],
                    "block_reason": rec["block_reason"],
                    "usable": self._usable(rec, name),
                })
            self._save(state)
            return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description="Show free-AI provider quotas.")
    ap.add_argument("--state", required=True, help="path of the JSON state file")
    ap.add_argument("--config", help="providers JSON (default: built-in starting figures)")
    ap.add_argument("command", choices=["status"], nargs="?", default="status")
    a = ap.parse_args(argv)
    cfg = load_config(a.config) if a.config else DEFAULT_CONFIG
    qt = QuotaTracker(a.state, cfg)
    rows = qt.status()
    for w in qt.warnings:
        print("warning: " + w, file=sys.stderr)
    print("%-12s %6s %6s %9s  %-25s %s" % ("provider", "used", "limit", "remaining", "next_reset (UTC)", "block"))
    for r in rows:
        block = "%s until %s" % (r["block_reason"], r["blocked_until"]) if r["blocked_until"] else "-"
        print("%-12s %6d %6d %9d  %-25s %s" % (r["provider"], r["used"], r["daily_limit"], r["remaining"], r["next_reset"], block))
    return 0


if __name__ == "__main__":
    sys.exit(main())
