"""Checks for the Stealth bypass/backoff state machine (no network needed).

Run: python3 scripts/test_stealth_backoff.py
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from utils.kuroko import pool  # noqa: E402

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


def reset():
    pool._stealth_failures = 0
    pool._stealth_backoff_until = 0.0
    pool._stealth_last_error = ""
    pool._stealth_fallbacks.update({"count": 0, "last_error": "", "last_time": 0.0})


print("=== proxy failure backoff ===")
reset()
before = time.time()
pool._note_direct_fallback("https://example.test/x", "timed out")
first = pool._stealth_backoff_until - before
check(0.5 <= first <= 2.5, f"first failure backs off ~1s (got {first:.1f}s)")

now = time.time()
pool._note_direct_fallback("https://example.test/x", "timed out")
second = pool._stealth_backoff_until - now
check(1.5 <= second <= 3.5, f"second failure backs off ~2s (got {second:.1f}s)")

for _ in range(10):
    pool._note_direct_fallback("https://example.test/x", "timed out")
capped = pool._stealth_backoff_until - time.time()
check(55.0 <= capped <= 60.5, f"backoff saturates at 60s (got {capped:.1f}s)")

print("=== non-network failures do not arm backoff ===")
reset()
pool._note_direct_fallback("https://example.test/x", "provider returned 500", proxy_failure=False)
check(pool._stealth_backoff_until == 0.0, "non-network error leaves the tunnel usable")
check(pool._stealth_fallbacks["count"] == 1, "bypass is still counted for the visor")

print("=== a cold start is reported but keeps the real failure ===")
reset()
pool._note_direct_fallback("https://example.test/x", "timed out")
pool._note_direct_fallback("https://example.test/x", "stealth tunnel is still starting", proxy_failure=False)
check("timed out" in pool._stealth_fallbacks["last_error"],
      "a cold-start bypass does not hide the real failure")
check(pool._stealth_fallbacks["count"] == 2, "both bypasses are counted")

reset()
pool._note_direct_fallback("https://example.test/x", "stealth tunnel is still starting", proxy_failure=False)
check("still starting" in pool._stealth_fallbacks["last_error"],
      "with no failure yet the bypass reason is shown")

print("=== success clears the streak ===")
reset()
pool._note_direct_fallback("https://example.test/x", "timed out")
pool._note_proxy_success()
check(pool._stealth_failures == 0 and pool._stealth_backoff_until == 0.0,
      "a proxied response resets failures and backoff")

print("=== probe retry gives a cold tunnel a second chance ===")
calls = []


def flaky(_url):
    calls.append(1)
    return len(calls) >= 2


check(pool._probe_with_retry(flaky, "socks5h://127.0.0.1:1", delay=0.01) is True,
      "probe retry succeeds on the second attempt")
check(len(calls) == 2, f"exactly two probes were made (got {len(calls)})")

calls.clear()
check(pool._probe_with_retry(lambda _u: False, "socks5h://127.0.0.1:1", delay=0.01) is False,
      "probe retry still reports a dead tunnel")
check(len(calls) == 0, "a failing probe is not retried by the caller")

print("=== status snapshot for the visor ===")
reset()
pool._note_direct_fallback("https://example.test/x", "timed out")
status = pool.get_stealth_status()
check(status["backoff_remaining"] > 0, "status exposes remaining backoff")
check("timed out" in status["last_error"], "status exposes the failure reason")
check(set(status) >= {"state", "failures", "fallbacks", "warm_proxy"},
      "status carries the fields the visor reads")

print(f"\n{passed} passed, {failed} failed.")
sys.exit(1 if failed else 0)
