#!/usr/bin/env python3
"""Checks for the stealth hardening pass (no network needed).

Covers: desired-endpoint validation on the warm fast path (mode/profile
switches must not keep serving the previous tunnel), custom-proxy URL
caching, benchmark score TTL, short-first probe timeouts, the fallback
prompt's bounded wait + non-permanent direct choice, the peer-dead visor
state, and stop_stealth_tunnels teardown.

Run: python3 scripts/test_stealth_hardening.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from utils.kuroko import pool  # noqa: E402
import utils.kuroko.tunnel as tunnel_mod  # noqa: E402

passed = 0
failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}")


class FakeSettings:
    def __init__(self, vals=None):
        self.vals = dict(vals or {})
        self.set_calls = []

    def value(self, key, default=None, type=None):  # noqa: A002 - QSettings-shaped
        v = self.vals.get(key, default)
        if type is not None:
            try:
                return type(v)
            except Exception:
                return v
        return v

    def setValue(self, key, value):
        self.set_calls.append((key, value))


class FakeMgr:
    def __init__(self, endpoint_id, url="socks5h://127.0.0.1:1080", running=True):
        self.endpoint_id = endpoint_id
        self.proxy_url = url
        self.is_running = running
        self.stopped = False

    def stop(self):
        self.stopped = True
        self.is_running = False


def warp_settings(**extra):
    vals = {
        "enable_stealth_proxy": True,
        "stealth_rotation_enabled": False,
        "stealth_proxy_mode": "warp",
    }
    vals.update(extra)
    return FakeSettings(vals)


# Save/restore all mutated globals around the whole run.
_saved = {
    "holder": list(pool._warm_tunnel_holder),
    "custom_url": pool._warm_custom_url,
    "custom_token": pool._warm_custom_token,
    "last_verified": pool._stealth_last_verified,
    "peer_dead": pool._stealth_peer_dead,
    "watchdog_token": pool._stealth_watchdog_token,
    "get_kuroko": tunnel_mod.get_kuroko,
}
try:
    print("=== desired endpoint resolution ===")
    check(pool._desired_stealth_endpoint(warp_settings()) == "warp", "warp mode wants warp")
    check(pool._desired_stealth_endpoint(warp_settings(stealth_proxy_mode="wireguard", stealth_active_wg_profile="sg.conf")) == "wg:sg.conf",
          "wireguard mode wants the active profile id")
    check(pool._desired_stealth_endpoint(warp_settings(stealth_proxy_mode="custom")) == "custom",
          "custom mode wants custom")
    check(pool._desired_stealth_endpoint(warp_settings(stealth_rotation_enabled=True)) is None,
          "rotation accepts any endpoint")
    check(pool._desired_stealth_endpoint(FakeSettings({"enable_stealth_proxy": False})) == "",
          "disabled stealth wants nothing")

    print("=== warm fast path honours the desired endpoint ===")
    dead_shared = FakeMgr("warp", running=False)
    tunnel_mod.get_kuroko = lambda: dead_shared
    pool._warm_tunnel_holder[:] = [FakeMgr("wg:other.conf")]
    check(pool._get_warm_proxy_url(warp_settings()) is None,
          "a WireGuard tunnel is not served when WARP is configured")
    pool._warm_tunnel_holder[:] = [FakeMgr("warp")]
    check(pool._get_warm_proxy_url(warp_settings()) == "socks5h://127.0.0.1:1080",
          "the matching tunnel is served")
    check(pool._get_warm_proxy_url(FakeSettings({"enable_stealth_proxy": False})) is None,
          "disabled stealth serves nothing")
    check(pool._get_warm_proxy_url(warp_settings(stealth_rotation_enabled=True)) == "socks5h://127.0.0.1:1080",
          "rotation accepts the held tunnel")

    print("=== custom proxy URL is cached, not re-probed per request ===")
    pool._warm_custom_url = "socks5h://127.0.0.1:9999"
    custom = warp_settings(stealth_proxy_mode="custom", stealth_proxy_custom_url="socks5h://127.0.0.1:9999")
    check(pool._get_warm_proxy_url(custom) == "socks5h://127.0.0.1:9999",
          "matching custom URL is served from cache")
    custom_other = warp_settings(stealth_proxy_mode="custom", stealth_proxy_custom_url="socks5h://127.0.0.1:1111")
    check(pool._get_warm_proxy_url(custom_other) is None,
          "a changed custom URL is not served stale")
    pool._warm_custom_url = None

    print("=== peer-dead state surfaces in status ===")
    import utils.settings as settings_mod

    # get_stealth_warmup_state() resolves settings itself, so pin them (and
    # the shared tunnel) here like the blocks above: with real QSettings
    # stealth disabled, _get_warm_proxy_url() returns None whatever tunnel
    # is held, and the "ready" branch below would depend on leaked state.
    orig_get_settings = settings_mod.get_settings
    orig_get_kuroko = tunnel_mod.get_kuroko
    try:
        settings_mod.get_settings = lambda: warp_settings()
        tunnel_mod.get_kuroko = lambda: FakeMgr("warp")
        pool._warm_tunnel_holder[:] = [FakeMgr("warp")]
        pool._warm_custom_url = None
        pool._stealth_last_verified = 0.0
        pool._stealth_peer_dead = True
        check(pool.get_stealth_warmup_state() == "offline",
              "a peer-dead tunnel does not report ready")
        status = pool.get_stealth_status()
        check(status.get("peer_dead") is True, "status exposes peer_dead")
        check(status.get("last_verified_age_s") is None, "status exposes unverified age as None")
        pool._stealth_peer_dead = False
        pool._stealth_last_verified = time.time() - 30
        check(pool.get_stealth_warmup_state() == "ready", "verified tunnel reports ready")
        check(abs(pool.get_stealth_status()["last_verified_age_s"] - 30) < 5,
              "status exposes verification age")
    finally:
        settings_mod.get_settings = orig_get_settings
        tunnel_mod.get_kuroko = orig_get_kuroko

    print("=== stop_stealth_tunnels tears everything down ===")
    shared = FakeMgr("warp")
    tunnel_mod.get_kuroko = lambda: shared
    held = FakeMgr("warp")
    pool._warm_tunnel_holder[:] = [held]
    pool._warm_custom_url = "socks5h://127.0.0.1:9999"
    pool.stop_stealth_tunnels()
    check(shared.stopped and held.stopped, "shared and held tunnels are stopped")
    check(pool._warm_tunnel_holder == [] and pool._warm_custom_url is None,
          "holders are cleared")
    check(pool._stealth_warmup_state == "idle", "state resets to idle")

    print("=== watchdog starts and records verification ===")
    mgr = FakeMgr("warp")
    pool._start_stealth_watchdog(mgr, mgr.proxy_url)
    check(pool._stealth_watchdog_thread is not None and pool._stealth_watchdog_thread.is_alive(),
          "watchdog thread is running")
    check(pool._stealth_last_verified > 0, "watchdog start stamps last-verified")
    pool._stealth_watchdog_token = None  # loop exits at next wake; daemon thread

    print("=== probe retry: short first timeout, long second ===")
    seen_timeouts = []

    def timed_probe(_url, timeout=None):
        seen_timeouts.append(timeout)
        return len(seen_timeouts) >= 2

    check(pool._probe_with_retry(timed_probe, "socks5h://127.0.0.1:1", delay=0.01) is True,
          "retry succeeds on second attempt")
    check(seen_timeouts == [3.0, 8.0], f"probe timeouts escalate 3s -> 8s (got {seen_timeouts})")

    print("=== benchmark score TTL ===")
    now = int(time.time())
    fake_scores = {
        "warp": {"ok": True, "speed_mbps": 5.0, "ping_ms": 100, "timestamp": now},
        "wg:old.conf": {"ok": True, "speed_mbps": 50.0, "ping_ms": 10, "timestamp": now - 30 * 24 * 3600},
    }
    orig_candidates = pool.StealthPoolManager.get_pool_candidates
    orig_scores = pool.get_endpoint_scores
    orig_cooldown = pool.is_endpoint_in_cooldown
    try:
        pool.StealthPoolManager.get_pool_candidates = classmethod(
            lambda cls, s=None: [{"id": "wg:old.conf"}, {"id": "warp"}]
        )
        pool.get_endpoint_scores = lambda s=None: fake_scores
        pool.is_endpoint_in_cooldown = lambda _id: False
        ordered = [c["id"] for c in pool.StealthPoolManager.get_eligible_candidates(FakeSettings())]
    finally:
        pool.StealthPoolManager.get_pool_candidates = orig_candidates
        pool.get_endpoint_scores = orig_scores
        pool.is_endpoint_in_cooldown = orig_cooldown
    check(ordered[0] == "warp", "a fresh modest score outranks a stale high score")

    print("=== fallback prompt: bounded wait, direct is not permanent ===")
    import utils.main_thread as mt

    orig_post = mt.post_to_main_thread
    fake_settings = FakeSettings({"enable_stealth_proxy": True})
    import utils.settings as settings_mod

    orig_get_settings = settings_mod.get_settings
    try:
        mt.post_to_main_thread = lambda fn: None  # dialog never appears (AFK user)
        settings_mod.get_settings = lambda: fake_settings
        started = time.time()
        choice = pool.prompt_stealth_fallback("tunnel down", timeout=0.2)
        elapsed = time.time() - started
    finally:
        mt.post_to_main_thread = orig_post
        settings_mod.get_settings = orig_get_settings
    check(choice == "direct", "an unanswered prompt proceeds direct for this download")
    check(elapsed < 5, f"the prompt does not hang the download ({elapsed:.1f}s)")
    check(all(k != "enable_stealth_proxy" for k, _v in fake_settings.set_calls),
          "choosing direct no longer disables stealth in settings")
finally:
    pool._warm_tunnel_holder[:] = _saved["holder"]
    pool._warm_custom_url = _saved["custom_url"]
    pool._warm_custom_token = _saved["custom_token"]
    pool._stealth_last_verified = _saved["last_verified"]
    pool._stealth_peer_dead = _saved["peer_dead"]
    pool._stealth_watchdog_token = _saved["watchdog_token"]
    tunnel_mod.get_kuroko = _saved["get_kuroko"]

print(f"\n{passed} passed, {failed} failed.")
sys.exit(1 if failed else 0)
