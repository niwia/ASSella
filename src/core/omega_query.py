"""Thin structured-result wrapper for read-only omega_factor JSON subcommands.

The read-only subcommands (``pics``, ``workshop-info``, ``manifest``) each
print a single JSON document on stdout and exit nonzero with a stderr
message on failure. This module spawns them fail-closed (proxy validated
before spawn, secrets never echoed into result details) and normalizes
every expected failure — missing binary, rejected proxy, timeout, cancel,
nonzero exit, malformed JSON — into an :class:`OmegaQueryResult` instead of
raising. Future read-only subcommands (list/diff/plan/verify) drop in via
:func:`run_omega_json` or a thin typed wrapper over it.

The ``diff``/``plan``/``verify`` wrappers below are offline by construction:
they accept no proxy/cell/login parameters and never forward any to
:func:`run_omega_json`, so Stealth ``require_proxy`` callers can run
previews/audits without fail-closed proxy rejection or bogus flags. Key
flags mirror main.rs precedence (``-depotkeys`` file entries win per depot,
``-depotkey`` is the fallback; both may be given).

No Qt imports: safe to use from headless workers and tests.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Optional

from core.download_engine import find_omega_binary

logger = logging.getLogger(__name__)

__all__ = [
    "OmegaQueryResult",
    "run_omega_json",
    "omega_pics",
    "omega_workshop_info",
    "omega_manifest",
    "omega_diff",
    "omega_plan",
    "omega_verify",
]

_PROXY_SCHEMES = {"socks5", "socks5h", "http"}
_STDERR_TAIL_CHARS = 500


@dataclass
class OmegaQueryResult:
    ok: bool
    data: Optional[dict] = None
    # One of {"binary_missing", "proxy_rejected", "timeout", "cancelled",
    # "nonzero_exit", "invalid_json", "io_error"} when ok is False; None on success.
    error_kind: Optional[str] = None
    detail: str = ""
    returncode: Optional[int] = None


def _scrub(text: str, proxy: Optional[str]) -> str:
    """Replace the exact proxy string in captured output with a redaction.

    Result details must never echo proxy URLs or embedded credentials, even
    if the worker itself printed one to stderr.
    """
    if proxy and proxy in text:
        return text.replace(proxy, "<redacted>")
    return text


def _stderr_tail(stderr: Optional[str], proxy: Optional[str]) -> str:
    tail = _scrub(stderr or "", proxy) if stderr else ""
    return tail[-_STDERR_TAIL_CHARS:]


def _watch_cancel(proc: subprocess.Popen, cancel_event) -> None:
    """Block until cancellation is signalled, then ask the worker to stop.

    Runs on a daemon thread: write the machine-mode cancel command, flush,
    and close stdin so the worker sees EOF as well.
    """
    while True:
        if cancel_event.wait(0.05):
            break
        if proc.poll() is not None:
            return
    stdin = proc.stdin
    if stdin is None:
        return
    try:
        stdin.write('{"cmd":"cancel"}\n')
        stdin.flush()
    except (BrokenPipeError, OSError, ValueError) as exc:
        logger.debug("omega_query cancel-notify write failed: %s", exc)
    try:
        stdin.close()
    except (BrokenPipeError, OSError, ValueError) as exc:
        logger.debug("omega_query cancel-notify close failed: %s", exc)


def _drain_stream(stream, parts) -> None:
    """Drain one pipe stream into ``parts`` until EOF (reader thread)."""
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            parts.append(chunk)
    except (BrokenPipeError, OSError, ValueError) as exc:
        logger.debug("omega_query output drain stopped: %s", exc)


def _stream_events(stream, on_event, state) -> None:
    """Read NDJSON event lines from one pipe stream (reader thread).

    ``verify_progress`` events are forwarded to ``on_event``; a callback
    exception is logged and never fails the verify. The ``verify_result``
    report and the first protocol error are stored in ``state``. The pipe
    is always drained to EOF so the worker can never block on a full pipe.
    """

    def _record_error(message: str) -> None:
        if state.get("error") is None:
            state["error"] = message

    try:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except (ValueError, json.JSONDecodeError) as exc:
                _record_error(f"malformed event line: {exc}")
                continue
            if not isinstance(value, dict):
                _record_error("non-object event line")
                continue
            event = value.get("event")
            if event == "verify_progress":
                try:
                    on_event(value)
                except Exception as exc:
                    # UI callbacks are best-effort: never fail the verify.
                    logger.debug("omega_query progress callback failed: %s", exc)
            elif event == "verify_result":
                report = value.get("report")
                if isinstance(report, dict):
                    state["report"] = report
                else:
                    _record_error("verify_result without an object report")
    except (BrokenPipeError, OSError, ValueError) as exc:
        logger.debug("omega_query event stream drain stopped: %s", exc)


def run_omega_json(
    args: list[str],
    *,
    proxy=None,
    require_proxy=False,
    cell_id=None,
    login_id=None,
    timeout=60.0,
    cancel_event=None,
    binary=None,
    on_event: Optional[Callable[[dict], None]] = None,
    stdin_json: Optional[dict] = None,
) -> OmegaQueryResult:
    """Run a read-only omega_factor subcommand and parse its JSON stdout.

    Expected failures return ``OmegaQueryResult(ok=False, ...)`` and never
    raise. ``proxy`` is validated fail-closed before spawn; its exact value
    is scrubbed from every captured-detail string.

    ``on_event`` switches stdout parsing to NDJSON: each ``verify_progress``
    object is passed to the callback on the reader thread (its exceptions
    are logged, never fatal) and the final ``verify_result`` object's
    ``report`` becomes ``data``. Without it the whole stdout is parsed as
    one JSON document, exactly as before.

    ``stdin_json``, when given, is written to the child's stdin as JSON and
    the pipe is closed immediately, for one-shot stdin readers such as
    ``pics --tokens-stdin``. Its content is never echoed into details or
    logs. With a ``cancel_event`` as well, stdin is already consumed, so the
    machine cancel protocol cannot use it: the worker is killed on cancel
    instead and reported as ``cancelled``.
    """
    stdin_text = json.dumps(stdin_json) if stdin_json is not None else None

    resolved = binary or find_omega_binary()
    if not resolved:
        return OmegaQueryResult(
            ok=False,
            error_kind="binary_missing",
            detail="omega_factor binary not found",
        )

    if require_proxy and not (proxy and str(proxy).strip()):
        return OmegaQueryResult(
            ok=False,
            error_kind="proxy_rejected",
            detail="proxy required but not supplied",
        )
    if proxy:
        scheme = urllib.parse.urlparse(str(proxy)).scheme.lower()
        if scheme not in _PROXY_SCHEMES:
            return OmegaQueryResult(
                ok=False,
                error_kind="proxy_rejected",
                detail="unsupported proxy scheme (allowed: socks5, socks5h, http)",
            )

    argv = [resolved, *args]
    if proxy:
        argv += ["-proxy", str(proxy)]
    if cell_id is not None:
        argv += ["-cellid", str(cell_id)]
    if login_id is not None:
        argv += ["-loginid", str(login_id)]
    if cancel_event is not None:
        argv += ["--machine"]

    try:
        proc = subprocess.Popen(
            argv,
            stdin=(
                subprocess.PIPE
                if cancel_event is not None or stdin_text is not None
                else subprocess.DEVNULL
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (FileNotFoundError, OSError) as exc:
        return OmegaQueryResult(
            ok=False,
            error_kind="binary_missing",
            detail=_scrub(f"failed to launch omega_factor binary: {exc}", proxy),
        )

    if stdin_text is not None:
        # One-shot stdin payload (e.g. --tokens-stdin): write and close now
        # so the worker's read-to-EOF returns. Never log the payload itself.
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError) as exc:
            logger.debug("omega_query stdin payload write failed: %s", exc)

    watcher = None
    if cancel_event is not None and stdin_text is None:
        watcher = threading.Thread(
            target=_watch_cancel, args=(proc, cancel_event), daemon=True
        )
        watcher.start()

    events = {"report": None, "error": None}
    if cancel_event is not None or on_event is not None:
        # Manual IO branch: communicate() would close stdin immediately,
        # and the Rust --machine token cancels itself on stdin EOF — so
        # with a cancel_event the pipe must stay open for the whole call.
        # Reader threads drain stdout/stderr while we poll for exit or
        # deadline (bounded by `timeout` exactly like communicate()).
        # Streaming progress (on_event) also needs the manual branch: the
        # stdout reader parses NDJSON line by line instead of buffering.
        try:
            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            readers = []
            if on_event is not None:
                stdout_reader = threading.Thread(
                    target=_stream_events,
                    args=(proc.stdout, on_event, events),
                    daemon=True,
                )
            else:
                stdout_reader = threading.Thread(
                    target=_drain_stream, args=(proc.stdout, stdout_parts), daemon=True
                )
            stdout_reader.start()
            readers.append(stdout_reader)
            stderr_reader = threading.Thread(
                target=_drain_stream, args=(proc.stderr, stderr_parts), daemon=True
            )
            stderr_reader.start()
            readers.append(stderr_reader)
            deadline = None if timeout is None else time.monotonic() + timeout
            timed_out = False
            killed_on_cancel = False
            while True:
                if proc.poll() is not None:
                    break
                if (
                    cancel_event is not None
                    and stdin_text is not None
                    and cancel_event.is_set()
                ):
                    # stdin was consumed by the payload, so the machine
                    # cancel protocol is unavailable: kill like a timeout.
                    killed_on_cancel = True
                    proc.kill()
                    proc.wait()
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    proc.kill()
                    proc.wait()
                    break
                time.sleep(0.02)
            try:
                if proc.stdin:
                    proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError) as exc:
                logger.debug("omega_query stdin close after exit failed: %s", exc)
            for reader in readers:
                reader.join(timeout=2.0)
            for stream, reader in zip((proc.stdout, proc.stderr), readers):
                if reader.is_alive():
                    # A grandchild inheriting the pipe keeps the reader
                    # blocked on the stream lock; close() would hang.
                    # Leave the wrapper for GC/process teardown instead.
                    continue
                try:
                    if stream:
                        stream.close()
                except (BrokenPipeError, OSError, ValueError) as exc:
                    logger.debug("omega_query stream close after exit failed: %s", exc)
            stdout = "".join(stdout_parts)
            stderr = "".join(stderr_parts)
        except Exception as exc:
            logger.debug("omega_query cancel-mode IO failed: %s", exc)
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception as kill_exc:
                logger.debug("omega_query kill after IO failure skipped: %s", kill_exc)
            return OmegaQueryResult(
                ok=False,
                error_kind="io_error",
                detail=_scrub(f"omega_query IO failed: {exc}", proxy),
                returncode=proc.returncode,
            )
        if timed_out or killed_on_cancel:
            if watcher is not None:
                watcher.join(timeout=2.0)
            kind = (
                "cancelled"
                if killed_on_cancel
                or (cancel_event is not None and cancel_event.is_set())
                else "timeout"
            )
            return OmegaQueryResult(
                ok=False,
                error_kind=kind,
                detail=_stderr_tail(stderr, proxy),
                returncode=proc.returncode,
            )
    else:
        try:
            # stdin (when a payload was supplied) is already written and
            # closed above; communicate() only drains stdout/stderr here.
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            if watcher is not None:
                watcher.join(timeout=2.0)
            kind = (
                "cancelled"
                if cancel_event is not None and cancel_event.is_set()
                else "timeout"
            )
            return OmegaQueryResult(
                ok=False,
                error_kind=kind,
                detail=_stderr_tail(stderr, proxy),
                returncode=proc.returncode,
            )

    if watcher is not None:
        watcher.join(timeout=2.0)

    if proc.returncode != 0:
        kind = (
            "cancelled"
            if cancel_event is not None and cancel_event.is_set()
            else "nonzero_exit"
        )
        detail = _stderr_tail(stderr, proxy) or (
            f"omega_factor exited with code {proc.returncode}"
        )
        return OmegaQueryResult(
            ok=False, error_kind=kind, detail=detail, returncode=proc.returncode
        )

    if on_event is not None:
        if events["error"] is not None:
            return OmegaQueryResult(
                ok=False,
                error_kind="invalid_json",
                detail=_scrub(
                    f"{events['error']}; stderr: {_stderr_tail(stderr, proxy)}",
                    proxy,
                ),
                returncode=0,
            )
        if events["report"] is None:
            return OmegaQueryResult(
                ok=False,
                error_kind="invalid_json",
                detail=_scrub(
                    "omega_factor emitted no verify_result event; "
                    f"stderr: {_stderr_tail(stderr, proxy)}",
                    proxy,
                ),
                returncode=0,
            )
        return OmegaQueryResult(ok=True, data=events["report"], returncode=0)

    text = (stdout or "").strip()
    try:
        parsed = json.loads(text)
    except (ValueError, json.JSONDecodeError) as exc:
        return OmegaQueryResult(
            ok=False,
            error_kind="invalid_json",
            detail=_scrub(
                f"invalid JSON output from omega_factor: {exc}; "
                f"stderr: {_stderr_tail(stderr, proxy)}",
                proxy,
            ),
            returncode=0,
        )
    if not isinstance(parsed, dict):
        return OmegaQueryResult(
            ok=False,
            error_kind="invalid_json",
            detail=_scrub(
                f"omega_factor returned non-object JSON; "
                f"stderr: {_stderr_tail(stderr, proxy)}",
                proxy,
            ),
            returncode=0,
        )
    return OmegaQueryResult(ok=True, data=parsed, returncode=0)


def _token_payload(access_tokens) -> dict:
    """Collect usable app access tokens for ``pics --tokens-stdin``.

    Keys must be int-able app ids; values are non-negative ints or decimal
    strings. Entries whose token is not parseable or is negative are
    skipped. Error messages name only the app id, never the token value.
    """
    apps = {}
    for key, value in access_tokens.items():
        app_id = int(key)
        try:
            token = int(str(value).strip())
        except (TypeError, ValueError) as e:
            logger.debug(f"[omega_pics] Skipping unparseable access token for app {app_id}: {e}")
            continue
        if token < 0:
            continue
        apps[str(app_id)] = token
    return apps


def omega_pics(
    app_ids,
    *,
    packages=None,
    access_tokens=None,
    follow_depotfromapp=True,
    **kw,
) -> OmegaQueryResult:
    """Fetch PICS product info for app ids and/or package ids.

    At least one id across ``app_ids``/``packages`` is required (ValueError
    if both are empty). ``access_tokens`` maps app id -> access token; usable
    tokens travel to the worker via stdin (``--tokens-stdin``) only and
    never appear in argv. Package access tokens are not supported: the
    worker requests packages with token 0, matching the Python PICS path.
    """
    ids = [int(i) for i in app_ids]
    pkg_ids = [int(p) for p in (packages or ())]
    if not ids and not pkg_ids:
        raise ValueError("app_ids or packages must not be empty")
    args = ["pics"]
    if ids:
        args += ["-app", ",".join(str(i) for i in ids)]
    if pkg_ids:
        args += ["-package", ",".join(str(p) for p in pkg_ids)]
    if not follow_depotfromapp:
        args.append("-no-depotfromapp")
    token_apps = _token_payload(access_tokens or {})
    stdin_json = None
    if token_apps:
        args.append("--tokens-stdin")
        stdin_json = {"apps": token_apps}
    return run_omega_json(args, stdin_json=stdin_json, **kw)


def omega_workshop_info(pubfile_ids, **kw) -> OmegaQueryResult:
    """Fetch workshop published-file details (non-empty; ValueError if empty)."""
    ids = [int(i) for i in pubfile_ids]
    if not ids:
        raise ValueError("pubfile_ids must not be empty")
    args = ["workshop-info", "-pubfile", ",".join(str(i) for i in ids)]
    return run_omega_json(args, **kw)


def omega_manifest(
    app_id,
    targets,
    *,
    out_dir=None,
    single_file=None,
    branch=None,
    depotkeys_file=None,
    depotkey=None,
    use_lancache=False,
    cdn_servers=(),
    **kw,
) -> OmegaQueryResult:
    """Fetch manifests for ``targets`` = [(depot_id, manifest_id), ...].

    Exactly one of ``out_dir`` (directory; ``-dir``) or ``single_file``
    (one target only; ``-out``) is required — both or neither raises
    ValueError, as does an empty target list.
    """
    pairs = [(int(depot), int(gid)) for depot, gid in targets]
    if not pairs:
        raise ValueError("targets must not be empty")
    if out_dir is not None and single_file is not None:
        raise ValueError("pass only one of out_dir or single_file")
    if out_dir is None and single_file is None:
        raise ValueError("out_dir or single_file required")
    args = [
        "manifest",
        "-app", str(int(app_id)),
        "-depot", ",".join(str(depot) for depot, _ in pairs),
        "-manifest", ",".join(str(gid) for _, gid in pairs),
    ]
    if branch is not None:
        args += ["-branch", str(branch)]
    if use_lancache:
        args.append("-use-lancache")
    for server in cdn_servers:
        args += ["-cdn-server", str(server)]
    if single_file is not None:
        args += ["-out", str(single_file)]
    else:
        args += ["-dir", str(out_dir)]
    if depotkeys_file is not None:
        args += ["-depotkeys", str(depotkeys_file)]
    if depotkey is not None:
        args += ["-depotkey", str(depotkey)]
    return run_omega_json(args, **kw)


def omega_diff(
    old_manifest,
    new_manifest,
    *,
    depotkeys_file=None,
    depotkey=None,
    filelist=None,
    timeout=60.0,
    binary=None,
) -> OmegaQueryResult:
    """Diff two manifest files offline (ValueError if either path is empty).

    No ``cancel_event``: the binary's diff is a fast in-memory parse that
    ignores ``--machine``. ``depotkeys_file`` and ``depotkey`` may both be
    given (main.rs precedence: keys-file entry per depot, single key as
    fallback).
    """
    if old_manifest is None or not str(old_manifest).strip():
        raise ValueError("old_manifest must not be empty")
    if new_manifest is None or not str(new_manifest).strip():
        raise ValueError("new_manifest must not be empty")
    args = ["diff", "-old", str(old_manifest), "-new", str(new_manifest)]
    if depotkeys_file is not None:
        args += ["-depotkeys", str(depotkeys_file)]
    if depotkey is not None:
        args += ["-depotkey", str(depotkey)]
    if filelist is not None:
        args += ["-filelist", str(filelist)]
    return run_omega_json(args, timeout=timeout, binary=binary)


def _inspect_depot_args(
    depots,
    manifest_files,
    app_id,
    depotkeys_file,
    depotkey,
    filelist,
) -> list[str]:
    """Shared plan/verify argv tail (main.rs build_inspect_specs semantics)."""
    depot_ids = [int(d) for d in depots]
    if not depot_ids:
        raise ValueError("depots must not be empty")
    files = [str(p) for p in manifest_files]
    if not files:
        raise ValueError("manifest_files must not be empty")
    if len(files) != 1 and len(files) != len(depot_ids):
        raise ValueError(
            "manifest_files must align with depots by position "
            "(or be a single shared entry, e.g. a directory)"
        )
    args = ["-depot", ",".join(str(d) for d in depot_ids)]
    for path in files:
        args += ["-manifestfile", path]
    if app_id is not None:
        args += ["-app", str(int(app_id))]
    if depotkeys_file is not None:
        args += ["-depotkeys", str(depotkeys_file)]
    if depotkey is not None:
        args += ["-depotkey", str(depotkey)]
    if filelist is not None:
        args += ["-filelist", str(filelist)]
    return args


def omega_plan(
    out_dir,
    depots,
    *,
    manifest_files,
    app_id=None,
    depotkeys_file=None,
    depotkey=None,
    filelist=None,
    validate=False,
    timeout=600.0,
    cancel_event=None,
    binary=None,
) -> OmegaQueryResult:
    """Plan an install under ``out_dir`` without writing (offline/read-only).

    ``manifest_files`` aligns with ``depots`` by position, or is a single
    shared entry (e.g. a directory — main.rs resolves per-depot files).
    ValueError on empty depots/manifest_files, count mismatch (multi-file
    case), or empty ``out_dir``.
    """
    if out_dir is None or not str(out_dir).strip():
        raise ValueError("out_dir must not be empty")
    args = [
        "plan",
        "-dir", str(out_dir),
        *_inspect_depot_args(
            depots, manifest_files, app_id, depotkeys_file, depotkey, filelist
        ),
    ]
    if validate:
        args.append("-validate")
    return run_omega_json(args, timeout=timeout, cancel_event=cancel_event, binary=binary)


def omega_verify(
    out_dir,
    depots,
    *,
    manifest_files,
    app_id=None,
    depotkeys_file=None,
    depotkey=None,
    filelist=None,
    timeout=600.0,
    cancel_event=None,
    binary=None,
    on_progress: Optional[Callable[[dict], None]] = None,
) -> OmegaQueryResult:
    """Verify the installed tree under ``out_dir`` read-only (offline).

    Same spec contract as :func:`omega_plan` minus ``validate`` (never
    passed; binary verify always hashes). Findings (``intact=False``) are
    data, not errors: the binary exits 0 and ``ok`` stays True.

    ``on_progress``, when given, asks the binary for NDJSON ``--progress``
    output: each ``verify_progress`` event dict is passed to the callback on
    the reader thread (callback exceptions are logged, never failing the
    verify) and the final ``verify_result`` report becomes ``data``.
    """
    if out_dir is None or not str(out_dir).strip():
        raise ValueError("out_dir must not be empty")
    args = [
        "verify",
        "-dir", str(out_dir),
        *_inspect_depot_args(
            depots, manifest_files, app_id, depotkeys_file, depotkey, filelist
        ),
    ]
    if on_progress is not None:
        args.append("--progress")
    return run_omega_json(
        args,
        timeout=timeout,
        cancel_event=cancel_event,
        binary=binary,
        on_event=on_progress,
    )
