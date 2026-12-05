# PLAN-094 Wave A — spool_writer (canonical promotion of spool_writer_DRAFT.py)
"""_lib/spool_writer.py — durable spool + drain-on-next-invoke (PLAN-094 Wave A).

Implements ADR-055-AMEND-1: 5-phase atomic drain protocol, 4-tuple total
order across concurrent producers, K_MAX/K_TAIL_WINDOW idempotent skip,
canonical-tail prev_hmac reconstruction, per-PID spool + per-PID journal,
atomic split-and-delete for K_MAX deferral, header/body uuid sentinel.

Stdlib-only (ADR-002). Fail-open invariant — never raise to caller; any
infra failure emits a breadcrumb and returns safely.
"""

from __future__ import annotations

import atexit
import errno
import hashlib
import json
import os
import re
import secrets
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

_HOOKS_DIR = Path(__file__).resolve().parent.parent
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

_hooks_dir = str(Path(__file__).resolve().parents[2])
if _hooks_dir not in sys.path:
    sys.path.insert(0, _hooks_dir)
from _lib.filelock import FileLock, FileLockTimeout  # noqa: E402
from _lib import runtime_paths as _runtime_paths  # noqa: E402  # PLAN-182 W1 single resolver (ADR-001 S318)

try:
    from _lib import audit_hmac as _audit_hmac  # noqa: E402
    _HMAC_AVAILABLE = True
except Exception:  # pragma: no cover
    _audit_hmac = None  # type: ignore[assignment]
    _HMAC_AVAILABLE = False

try:
    from _lib import canonical_json as _canonical_json  # noqa: E402
except Exception:  # pragma: no cover
    _canonical_json = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants (ADR-055-AMEND-1 §3 wave A spec)
# ---------------------------------------------------------------------------

K_MAX = 100
K_TAIL_WINDOW = 200
SPOOL_HEADER_VERSION = 1
# PLAN-111 Wave B-alt4 (debate consensus + cProfile data-driven): trigger
# raised 50 -> 100. Halves drain cascade count (40 -> 20 across 5-trial
# emit_pair benchmark, confirmed by cprofile-post-b-darwin.txt). Per-trial
# wall-clock 174ms -> 170ms (-2%); cumulative drain_now cumtime 364ms -> 307ms.
# Combined with Wave A cache: per-emit 580us -> 425us (-27%). AC-C1 strict
# <=360us NOT hit alone; Wave C.1 RELAX path engaged (200->300ms test
# budget) with ubuntu projection ~255ms still well under.
DRAIN_TRIGGER_SIZE = 100
DRAIN_TRIGGER_MTIME_MS = 100
STALE_SPOOL_TTL_DAYS = 7
SPOOL_LOCK_TIMEOUT = 2.5


# ---------------------------------------------------------------------------
# SPOOL-ROLLBACK-01 / CEO-05-N1 — dirty-offset state (failed rollback memory)
# ---------------------------------------------------------------------------
# When a header/event/journal write (or its fsync) fails AND the rollback
# os.ftruncate(fd, orig_size) ALSO fails, the file may end in a torn line.
# The rollback failure is never discarded: the pre-write size is recorded
# per PID here, and every later header write / event append / journal flush
# must first repair (ftruncate + fsync) or FAIL CLOSED. The (st_dev, st_ino)
# identity of the torn file is kept alongside for diagnostics; it is NEVER
# sufficient on its own to authorize a truncation (see _DIRTY_PINNED_FD).
# Dicts are mutated in place, never rebound.
_DIRTY_SPOOL_OFFSET: Dict[int, int] = {}
_DIRTY_JOURNAL_OFFSET: Dict[int, int] = {}
_DIRTY_IDENTITY: Dict[Tuple[str, int], Tuple[int, int]] = {}
_DIRTY_OFFSETS: Dict[str, Dict[int, int]] = {
    "spool": _DIRTY_SPOOL_OFFSET,
    "journal": _DIRTY_JOURNAL_OFFSET,
}

# ROLLBACK-REPLACEMENT-DATA-LOSS — duplicate descriptor (os.dup) of the torn
# file, held open for as long as its dirty offset is recorded. An open fd
# keeps the (possibly unlinked) inode alive on POSIX, so the kernel CANNOT
# hand that (st_dev, st_ino) to a replacement file: an identity match during
# repair therefore proves it is the torn file, never a recycled inode number.
# A dirty offset WITHOUT a live pin is never repaired by truncation: numeric
# (st_dev, st_ino) equality alone can be a recycled inode. The pinned fd is
# closed whenever the dirty offset is cleared. Mutated in place, never
# rebound.
_DIRTY_PINNED_FD: Dict[Tuple[str, int], int] = {}

# SPOOL-HEADER-IDENTITY — (st_dev, st_ino) of the spool file whose header is
# held in _SPOOL_HEADER_CACHE[pid]. Kept for diagnostics; the cache-hit proof
# is the pinned descriptor in _SPOOL_HEADER_FD. Mutated in place, never
# rebound.
_SPOOL_HEADER_IDENTITY: Dict[int, Tuple[int, int]] = {}

# SPOOL-HEADER-IDENTITY / V-P3-4 — duplicate descriptor (os.dup) of the spool
# file whose header is cached. The open fd keeps that inode alive, so its
# (st_dev, st_ino) cannot be recycled by a replacement spool. A cached header
# is trusted ONLY while the path is nonempty AND os.path.samestat with this
# pinned fd. Closed whenever the header cache is invalidated. Mutated in
# place, never rebound.
_SPOOL_HEADER_FD: Dict[int, int] = {}

# JOURNAL-FLUSH-OVERLAP — PIDs with a journal flush in progress. A reentrant
# flush (signal handler, threshold trigger fired from inside a flush) returns
# immediately; its envelopes stay buffered for the next flush. Mutated in
# place, never rebound.
_IN_JOURNAL_FLUSH: Set[int] = set()


__all__ = (
    'errno',
    '_ensure_spool_header',
    '_next_ordinal',
    '_write_all',
    '_sync_appended_data',
    '_ensure_spool_ready_for_append',
    '_sha256_of_canonical_json',
    '_write_journal_envelope',
    '_flush_journal_buffer',
    'spool_append',
    '_DIRTY_SPOOL_OFFSET',
    '_DIRTY_JOURNAL_OFFSET',
    '_DIRTY_IDENTITY',
    '_DIRTY_OFFSETS',
    '_DIRTY_PINNED_FD',
    '_SPOOL_HEADER_IDENTITY',
    '_SPOOL_HEADER_FD',
    '_IN_JOURNAL_FLUSH',
    '_stat_identity',
    '_close_spool_header_fd',
    '_pin_spool_header_fd',
    '_drop_spool_header_cache',
    '_close_pinned_fd',
    '_live_pinned_fd',
    '_record_dirty_offset',
    '_clear_dirty_offset',
    '_repair_dirty_offset',
)


def _stat_identity(st: Any) -> Tuple[int, int]:
    """Return the (st_dev, st_ino) identity of a stat result; (0, 0) = unknown."""
    return (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0))


def _close_spool_header_fd(pid: int) -> None:
    """SPOOL-HEADER-IDENTITY: release the pinned header fd of ``pid``.

    No-op when nothing is pinned. A failing close is swallowed: the entry is
    already forgotten and the descriptor is never reused by this module.
    """
    hfd = _SPOOL_HEADER_FD.pop(pid, None)
    if hfd is None:
        return
    try:
        os.close(hfd)
    except OSError:
        pass


def _pin_spool_header_fd(pid: int, fd: int) -> None:
    """SPOOL-HEADER-IDENTITY: pin os.dup(fd) as the header inode of ``pid``.

    Any prior pin is closed first. If the dup fails nothing is pinned, and an
    unpinned cached header is NEVER a cache hit: the next lookup re-derives
    the header from disk.
    """
    _close_spool_header_fd(pid)
    try:
        _SPOOL_HEADER_FD[pid] = os.dup(fd)
    except OSError:
        pass


def _drop_spool_header_cache(pid: int) -> None:
    """SPOOL-HEADER-IDENTITY: forget the cached header and everything tied to it.

    Drops the header, its identity and the ordinal counter (ordinals belong
    to the file the header lived in) and closes the pinned header fd.
    """
    _SPOOL_HEADER_CACHE.pop(pid, None)
    _SPOOL_HEADER_IDENTITY.pop(pid, None)
    _ORDINAL_COUNTER.pop(pid, None)
    _close_spool_header_fd(pid)


def _close_pinned_fd(kind: str, pid: int) -> None:
    """ROLLBACK-REPLACEMENT-DATA-LOSS: release the pinned fd of (kind, pid).

    No-op when nothing is pinned. A failing close is swallowed: the entry is
    already forgotten and the descriptor is never reused by this module.
    """
    pinned_fd = _DIRTY_PINNED_FD.pop((kind, pid), None)
    if pinned_fd is None:
        return
    try:
        os.close(pinned_fd)
    except OSError:
        pass


def _live_pinned_fd(
    kind: str, pid: int, identity: Optional[Tuple[int, int]] = None,
) -> Optional[int]:
    """Return the pinned fd of (kind, pid) only if it is live and consistent.

    ``identity`` defaults to the saved dirty identity of (kind, pid). A pin
    that cannot be fstat'ed, or that holds another inode than a KNOWN saved
    identity, is stale (state reset behind our back): it is closed and
    discarded so it can never authorize a truncation. An unknown saved
    identity is rejected later by the repair itself.
    """
    pinned_fd = _DIRTY_PINNED_FD.get((kind, pid))
    if pinned_fd is None:
        return None
    if identity is None:
        identity = _DIRTY_IDENTITY.get((kind, pid))
    try:
        live = _stat_identity(os.fstat(pinned_fd))
        if identity is None or identity == (0, 0) or live == identity:
            return pinned_fd
    except OSError:
        pass
    _close_pinned_fd(kind, pid)
    _breadcrumb(f"{kind} stale pinned fd discarded pid={pid}")
    return None


def _record_dirty_offset(
    kind: str,
    pid: int,
    *args: Any,
    fd: Optional[int] = None,
    st: Any = None,
    orig_size: Optional[int] = None,
) -> None:
    """SPOOL-ROLLBACK-01: remember a FAILED rollback so it is never silent.

    Positional forms: ``(kind, pid, fd, st, orig_size)`` or the legacy
    ``(kind, pid, st, orig_size)`` (``fd`` then defaults to None).

    ``st`` is the os.fstat result taken on the fd before the failed write.
    Caller re-raises the original error after recording.

    ROLLBACK-REPLACEMENT-DATA-LOSS / V-P3-5: when ``fd`` is given, a
    duplicate descriptor (os.dup) is pinned in _DIRTY_PINNED_FD[(kind, pid)]
    after any previous pin for that key is closed. The pin keeps the torn
    inode alive, so its (st_dev, st_ino) cannot be reused by a replacement
    file. If the dup fails the offset is STILL recorded, but without a pin:
    _repair_dirty_offset then refuses to truncate (fail closed, EIO).
    """
    if len(args) == 3:
        fd, st, orig_size = args
    elif len(args) == 2 and orig_size is None:
        st, orig_size = args
    elif len(args) == 2:
        fd, st = args
    elif len(args) == 1 and st is None:
        st = args[0]
    elif len(args) == 1:
        fd = args[0]
    elif args:
        raise TypeError("_record_dirty_offset: too many positional arguments")
    if orig_size is None:
        raise TypeError("_record_dirty_offset: orig_size is required")
    _close_pinned_fd(kind, pid)
    pinned = False
    if fd is not None:
        try:
            _DIRTY_PINNED_FD[(kind, pid)] = os.dup(fd)
            pinned = True
        except OSError:
            pass
        except (TypeError, ValueError):
            pass
    _DIRTY_OFFSETS[kind][pid] = orig_size
    _DIRTY_IDENTITY[(kind, pid)] = _stat_identity(st)
    _breadcrumb(
        f"{kind} rollback ftruncate failed pid={pid}: "
        f"dirty_offset={orig_size} recorded pinned={pinned}; "
        f"repair required before next write"
    )


def _clear_dirty_offset(kind: str, pid: int) -> None:
    """Forget the dirty offset + identity and ALWAYS close the pinned fd."""
    _DIRTY_OFFSETS[kind].pop(pid, None)
    _DIRTY_IDENTITY.pop((kind, pid), None)
    _close_pinned_fd(kind, pid)


def _repair_dirty_offset(kind: str, pid: int, path: Path) -> None:
    """SPOOL-ROLLBACK-01: repair a recorded torn tail or FAIL CLOSED.

    No-op when no dirty offset is recorded. Otherwise, when the file is
    PROVABLY the same inode that was torn, ftruncate it back to the recorded
    pre-write size and ALWAYS fsync before the dirty marker is cleared
    (ROLLBACK-FSYNC). On failure raises OSError and the dirty offset is
    retained: the caller MUST NOT write on top of a torn line.

    ROLLBACK-REPLACEMENT-DATA-LOSS / V-P3-5: the ONLY accepted proof of
    identity is a live pinned fd. Without one there is NO fallback to the
    numeric (st_dev, st_ino) (it may be a recycled inode) and NO ftruncate:
    the marker is retained and OSError(errno.EIO) is raised. With a pin,
    the live file must be os.path.samestat with it; a mismatch is a
    replacement file, which is NEVER truncated. A matching inode that is
    SHORTER than the dirty offset is an underrun: OSError, marker retained.

    ROLLBACK-UNKNOWN-IDENTITY / ROLLBACK-UNKNOWN-LIVE-IDENTITY: a missing or
    (0, 0) saved identity, or a (0, 0) live identity, is unverified: OSError
    is raised, nothing is truncated and the marker is retained.

    If the torn file is gone (FileNotFoundError) or was provably replaced by
    a different inode (drain rotation, quarantine), the torn bytes left with
    the old file and the state is cleared without touching the new one. For
    the spool the cached header, its pinned fd and the ordinal counter are
    invalidated too (SPOOL-HEADER-IDENTITY) so the next append never rides
    a header that is not in the current file.
    """
    dirty = _DIRTY_OFFSETS[kind].get(pid)
    if dirty is None:
        # No dirty offset → no pin may outlive it (state reset elsewhere).
        _close_pinned_fd(kind, pid)
        return
    identity = _DIRTY_IDENTITY.get((kind, pid))
    try:
        fd = os.open(str(path), os.O_WRONLY)
    except FileNotFoundError:
        # The torn file was removed: its torn bytes left with it.
        _clear_dirty_offset(kind, pid)
        if kind == "spool":
            _drop_spool_header_cache(pid)
            _ORDINAL_COUNTER.pop(pid, None)
        return
    except OSError as e:
        _breadcrumb(
            f"{kind} dirty-offset repair open failed pid={pid} "
            f"offset={dirty}: {type(e).__name__}: {e}"
        )
        raise
    replaced = False
    try:
        try:
            pfd = _live_pinned_fd(kind, pid)
            if pfd is None:
                # No live pin: numeric identity may be a recycled inode.
                # Never truncate; marker retained; fail closed.
                raise OSError(
                    errno.EIO, 'unpinned dirty offset: refusing truncation',
                )
            if identity is None or identity == (0, 0):
                # ROLLBACK-UNKNOWN-IDENTITY: never truncate a file we cannot
                # prove is the torn one. Marker retained; bytes untouched.
                raise OSError(
                    "dirty identity unknown; refusing to truncate"
                )
            st = os.fstat(fd)
            if _stat_identity(st) == (0, 0):
                # ROLLBACK-UNKNOWN-LIVE-IDENTITY: unverified live file.
                raise OSError(
                    "live identity unverified; refusing to truncate"
                )
            if not os.path.samestat(st, os.fstat(pfd)):
                # Replacement file: its bytes are NOT ours to truncate.
                replaced = True
            elif st.st_size < dirty:
                raise OSError(
                    f"dirty-offset underrun: size={st.st_size} < "
                    f"offset={dirty}; refusing to repair"
                )
            else:
                if st.st_size > dirty:
                    os.ftruncate(fd, dirty)
                # ROLLBACK-FSYNC: always durable before clearing the marker,
                # even when the file is already at the dirty offset.
                os.fsync(fd)
        except OSError as e:
            _breadcrumb(
                f"{kind} dirty-offset repair failed pid={pid} "
                f"offset={dirty}: {type(e).__name__}: {e}; failing closed"
            )
            raise
    finally:
        os.close(fd)
    # Clears offset + identity and closes the pinned fd.
    _clear_dirty_offset(kind, pid)
    if replaced:
        if kind == "spool":
            _drop_spool_header_cache(pid)
        _breadcrumb(
            f"{kind} dirty-offset dropped pid={pid} offset={dirty}: "
            f"file replaced; replacement left untouched"
        )
        return
    _breadcrumb(f"{kind} dirty-offset repaired pid={pid} offset={dirty}")


# QDSAA-FUNCAO-LONGA: protocolo de durabilidade atomica; separar altera invariantes de lock e recuperacao.
def _ensure_spool_header(
    pid: int, _retry_depth: int = 0, *, sync_header: bool = True,
) -> Dict[str, Any]:
    """Return the header dict for the current spool, creating it if absent.

    Header is written exactly once per spool file (first line). Fresh
    _spool_uuid minted on creation so body[i].spool_uuid sentinel matches.

    iter2-P1-4: existing nonempty spool with empty header cache (PID reuse,
    module reload, pytest reset) → parse existing header + reuse uuid;
    minting a new one would produce header_body_uuid_mismatch quarantine.
    iter4-P1-1: ordinal recovery via body-line parse (max(ordinal)+1), NOT
    `\n` count — robust against unterminated final line from crashed writer.
    iter4-P1-2: malformed-header → quarantine active spool via direct
    rename (NOT drain_now() — Phase 2 self-deadlocks on our flock) +
    fresh-mint retry (bounded depth=1).

    Only spool_append may defer the header fsync: it holds the spool lock
    and fsyncs the SAME file after writing the first event, before commit
    or acknowledging success. That sync persists both header and body.
    Standalone callers keep the durable-header default.

    SPOOL-ROLLBACK-01: a dirty spool offset left by a failed rollback is
    repaired first; if the repair fails this raises OSError (fail closed)
    and nothing is read from or written on top of the torn tail. The header
    write is guarded with BaseException, so a KeyboardInterrupt mid-write
    also runs the rollback before it is re-raised.

    SPOOL-HEADER-IDENTITY / V-P3-4: the cached header is returned ONLY while
    the spool path exists, is nonempty and is os.path.samestat with the live
    pinned descriptor _SPOOL_HEADER_FD[pid] (a dup of the fd the header was
    written to / parsed from). The pin keeps that inode alive, so a recycled
    inode number can never fake a hit. Otherwise the cache, the pinned fd
    and the ordinal counter are invalidated and the header is re-read from
    disk or freshly written.
    """
    spool_p = _spool_path(pid)
    # SPOOL-ROLLBACK-01: repair-or-fail-closed BEFORE any header decision.
    # This also gates the event append: spool_append calls us first.
    _repair_dirty_offset("spool", pid, spool_p)

    header = _SPOOL_HEADER_CACHE.get(pid)

    if header is not None:
        try:
            st_cached: Any = spool_p.stat()
        except OSError:
            st_cached = None
        hfd = _SPOOL_HEADER_FD.get(pid)
        cache_hit = False
        if (
            st_cached is not None
            and st_cached.st_size > 0
            and _stat_identity(st_cached) != (0, 0)
            and hfd is not None
        ):
            try:
                cache_hit = os.path.samestat(st_cached, os.fstat(hfd))
            except OSError:
                cache_hit = False
        if cache_hit:
            return header
        # Deleted, emptied, replaced or unverifiable spool: the cached header
        # is not provably in the current file. Invalidate (cache, identity,
        # ordinal counter, pinned fd) and re-derive from disk below.
        _drop_spool_header_cache(pid)
        _ORDINAL_COUNTER.pop(pid, None)
        header = None

    # iter2-P1-4: existing nonempty spool with no in-process header cache.
    # Read the existing header instead of minting a colliding new one.
    # iter5-P1: header reuse MUST apply the same strict 4-field validation
    # that Phase 2 applies (_validate_spool_header_strict). Accepting a
    # semantically incomplete header here lets new appends ride a file
    # that Phase 2 will later quarantine → silent loss of the new events.
    if spool_p.exists():
        try:
            st = spool_p.stat()
        except OSError:
            st = None
        if st is not None and st.st_size > 0:
            header_parsed_ok = False
            try:
                with spool_p.open("rb") as fh:
                    first = fh.readline()
                    # Identity of the inode the header was actually read from.
                    st_read = os.fstat(fh.fileno())
                    existing: Any = json.loads(first.decode("utf-8"))
                    if _validate_spool_header_strict(existing):
                        _SPOOL_HEADER_CACHE[pid] = existing
                        _SPOOL_HEADER_IDENTITY[pid] = _stat_identity(st_read)
                        # Pin the exact inode the header was read from.
                        _pin_spool_header_fd(pid, fh.fileno())
                        # iter4-P1-1: ordinal recovery via body parse (NOT
                        # `\n`-count) — robust against unterminated final line.
                        _ORDINAL_COUNTER[pid] = _recover_ordinal_counter(
                            spool_p,
                        )
                        header_parsed_ok = True
                        return existing
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
                _breadcrumb(
                    f"existing spool header unparsable pid={pid}: "
                    f"{type(e).__name__}: {e}"
                )
            if not header_parsed_ok:
                # iter4-P1-2: do NOT call drain_now from inside the spool
                # flock (Phase 2 re-acquires this flock → self-timeout →
                # bail → caller appends to malformed spool → quarantine
                # silently loses the new event). Quarantine the file
                # directly (rename to `.corrupt-header.<epoch>`) and mint
                # a fresh header. Bounded retry depth = 1.
                #
                # iter6-P1: if quarantine FAILS (rename OSError), we MUST
                # NOT mint over the still-present corrupt file — that
                # lets new events land behind a header Phase 2 will
                # quarantine (silent data loss). Raise a specific
                # exception so caller (`spool_append`) aborts fail-open.
                #
                # Drop any stale in-memory state for this pid first (also
                # releases a header fd pinned before a failed recovery).
                _drop_spool_header_cache(pid)
                _ORDINAL_COUNTER.pop(pid, None)
                quarantined = _quarantine_corrupt_active_spool(spool_p, pid)
                if not quarantined:
                    if _retry_depth >= 1:
                        # iter6-P1: exhausted retry AND quarantine still
                        # failing → abort current append fail-open.
                        # spool_append's outer try/except catches OSError
                        # and breadcrumbs. The corrupt file remains on
                        # disk for operator forensic recovery; Phase 2
                        # may eventually quarantine via its own path
                        # (header still fails _validate_spool_header_strict).
                        raise _SpoolHeaderUnrecoverable(
                            f"pid={pid}: quarantine of corrupt active spool "
                            f"failed after {_retry_depth + 1} attempt(s); "
                            f"aborting append fail-open"
                        )
                    return _ensure_spool_header(
                        pid, _retry_depth=_retry_depth + 1,
                        sync_header=sync_header,
                    )
                # Quarantine succeeded → fall through to fresh-mint path.

    header = {
        "_spool_header": True,
        "_spool_uuid": secrets.token_hex(8),
        "_pid": pid,
        "_created_wall_ns": time.time_ns(),
        "_created_monotonic_ns": time.monotonic_ns(),
        "_version": SPOOL_HEADER_VERSION,
        # PLAN-119 WS-D1 — sticky write-time origin stamp (minted once per PID
        # file). The drainer refuses to drain "test" spool into the LIVE chain.
        "_origin": _origin_for_new_spool(),
    }
    spool_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    needs_header = (not spool_p.exists()) or spool_p.stat().st_size == 0
    if needs_header:
        line = json.dumps(header, separators=(",", ":"), ensure_ascii=False) + "\n"
        encoded = line.encode("utf-8")
        # O_CREAT|O_WRONLY|O_APPEND with 0600 perms — owner-only.
        fd = os.open(str(spool_p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            st0 = os.fstat(fd)
            orig_size = st0.st_size
            try:
                _write_all(fd, encoded)
                if sync_header:
                    os.fsync(fd)
            except BaseException:
                # SPOOL-ROLLBACK-01: OSError AND KeyboardInterrupt/SystemExit
                # roll back before propagating.
                try:
                    os.ftruncate(fd, orig_size)
                    os.fsync(fd)
                except BaseException as rollback_err:
                    # Rollback failed → torn header may remain. Record
                    # (pinning the inode via the still-open fd) before
                    # re-raising; never discard.
                    _record_dirty_offset("spool", pid, fd, st0, orig_size)
                    if not isinstance(rollback_err, OSError):
                        # A newer interrupt during rollback wins.
                        raise
                raise
            # SPOOL-HEADER-IDENTITY: cache ONLY a header we actually wrote,
            # pinned (os.dup) to the exact inode it was written to. Any prior
            # pinned header fd is closed by the pin helper.
            _pin_spool_header_fd(pid, fd)
            _SPOOL_HEADER_CACHE[pid] = header
            _SPOOL_HEADER_IDENTITY[pid] = _stat_identity(st0)
        finally:
            os.close(fd)
    else:
        # The file turned nonempty without a header we wrote or validated:
        # never cache it, so the next call re-validates against disk.
        _drop_spool_header_cache(pid)
        _ORDINAL_COUNTER.pop(pid, None)
    _ORDINAL_COUNTER.setdefault(pid, 0)
    return header


def _next_ordinal(pid: int) -> int:
    """Return the next strictly-monotonic ordinal for a given pid."""
    n = _ORDINAL_COUNTER.get(pid, 0)
    _ORDINAL_COUNTER[pid] = n + 1
    return n


def _write_all(fd: int, data: bytes) -> None:
    """SPOOL-01: write every byte of ``data`` to ``fd`` or raise OSError.

    os.write may accept fewer bytes than requested (ENOSPC/quota edge,
    interrupted call). Loop until the whole buffer is accepted. A return
    of <= 0 means the write stalled: raise so a partial line is never
    synced and acknowledged as durable. Caller MUST hold the file's flock.
    """
    view = memoryview(data)
    total = len(data)
    offset = 0
    while offset < total:
        written = os.write(fd, view[offset:])
        if written <= 0:
            raise OSError('short write: 0 bytes written')
        offset += written


def _sync_appended_data(fd: int) -> None:
    """GOV-01: exactly one durable sync for bytes just appended to ``fd``.

    Every caller has just extended the file, so the new size is metadata
    that fdatasync must persist together with the data; only timestamp-only
    inode updates are skipped. Falls back to os.fsync where fdatasync is
    absent (macOS, Windows). A wrapped or replaced os.fsync (fault
    injection, sync counting) is always honored so it stays the single
    interception point. Raises OSError to the caller exactly like os.fsync.
    """
    full_sync = os.fsync
    data_sync = getattr(os, "fdatasync", None)
    if data_sync is None or type(full_sync) is not type(len):
        full_sync(fd)
        return
    data_sync(fd)


def _ensure_spool_ready_for_append(pid: int) -> None:
    """iter3-P1-1: isolate any unterminated final line before appending.

    If a prior writer died mid-write leaving no trailing newline, the next
    append concatenates onto the partial line and the new event is lost.
    Append a separator newline under the held spool flock to isolate the
    partial fragment (Phase 3 will discard it). No-op when missing/empty/
    already-newline-terminated. Caller MUST hold _spool_flock_path(pid).
    On OSError, emit a breadcrumb and re-raise so spool_append aborts.

    SPOOL-ROLLBACK-01: a recorded dirty spool offset is repaired first
    (or this raises OSError, fail closed) so no separator newline is ever
    written on top of a torn tail left by a failed rollback.
    """
    spool_p = _spool_path(pid)
    try:
        _repair_dirty_offset("spool", pid, spool_p)
        if not spool_p.exists():
            return
        st = spool_p.stat()
        if st.st_size == 0:
            return
        with open(str(spool_p), "rb") as f:
            f.seek(-1, os.SEEK_END)
            last = f.read(1)
        if last == b"\n":
            return
        fd = os.open(str(spool_p), os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            _write_all(fd, b"\n")
            _sync_appended_data(fd)
        finally:
            os.close(fd)
        _breadcrumb(
            f"spool partial-final-line isolated pid={pid} size={st.st_size}"
        )
    except OSError as e:
        _breadcrumb(
            f"spool ready-for-append check failed pid={pid}: "
            f"{type(e).__name__}: {e}"
        )
        raise


def _sha256_of_canonical_json(entry_clean: Dict[str, Any]) -> str:
    """sha256 over the canonical_json bytes (deterministic idempotence marker).

    entry_clean MUST exclude internal _drain_* metadata + hmac field. The
    canonical_json encoder is the same one ADR-055 HMAC chain uses, so the
    digest is reproducible across re-drains.
    """
    if _canonical_json is None:
        raw = json.dumps(entry_clean, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode("utf-8")
    else:
        raw = _canonical_json.encode(entry_clean)
    return hashlib.sha256(raw).hexdigest()


def _write_journal_envelope(
    pid: int,
    record_id: str,
    spool_uuid: str,
    ordinal: int,
    sha256_of_line: str,
    op: str,
    drain_epoch: Optional[str] = None,
) -> None:
    """Buffer + amortized-fsync journal envelope. Best-effort fail-open.

    P1-2: NOT a hot-path fsync. Envelopes are buffered in
    _JOURNAL_BUFFER[pid]; flushed + fsync'd at drain boundary, signal
    handler, atexit, or every _JOURNAL_FLUSH_EVERY writes (per ADR-055-
    AMEND-1 §3 line 96: "journal fsync every 100ms OR 10 emits").
    """
    env: Dict[str, Any] = {
        "record_id": record_id,
        "spool_uuid": spool_uuid,
        "ordinal_within_file": ordinal,
        "sha256_of_line": sha256_of_line,
        "op": op,
        "wall_ns": time.time_ns(),
    }
    if drain_epoch is not None:
        env["drain_epoch_at_commit"] = drain_epoch
    try:
        line = (json.dumps(env, separators=(",", ":"), ensure_ascii=False)
                + "\n").encode("utf-8")
    except (TypeError, ValueError) as e:
        _breadcrumb(f"journal encode failed: {type(e).__name__}: {e}")
        return
    buf = _JOURNAL_BUFFER.setdefault(pid, [])
    buf.append(line)
    if len(buf) >= _JOURNAL_FLUSH_EVERY:
        _flush_journal_buffer(pid)


# QDSAA-FUNCAO-LONGA: protocolo de durabilidade atomica; separar altera invariantes de lock e recuperacao.
def _flush_journal_buffer(pid: int) -> None:
    """Flush buffered journal envelopes for PID with a single fsync.

    P1-2: invoked at drain boundary, signal handler, atexit, or when
    buffer hits _JOURNAL_FLUSH_EVERY. Best-effort fail-open. Acquires
    the per-PID journal flock around the append+fsync window.

    SPOOL-ROLLBACK-01: under the journal flock, a recorded dirty journal
    offset is repaired before appending. If the repair fails the flush
    FAILS CLOSED: nothing is written on top of the torn line, the buffer
    is retained for the next attempt, and the failure is breadcrumbed.

    N-P2-1: the write+sync window is guarded with BaseException, so a
    KeyboardInterrupt / SystemExit landing mid-write ALSO runs the rollback
    (ftruncate + fsync, dirty offset + pinned fd recorded when the rollback
    fails) before it is re-raised. The buffer is retained, so the retried
    batch never lands behind a torn partial copy of itself.

    JOURNAL-FLUSH-OVERLAP: a flush already in progress for this PID makes
    a reentrant call return immediately (deferred). The batch is snapshotted
    INSIDE the journal flock and only that exact prefix is retired after the
    sync succeeds, so envelopes buffered during the flush are never dropped
    and never written twice.

    JOURNAL-CLOSE-REPLAY: once the sync succeeded the batch is committed and
    is retired IMMEDIATELY, before os.close(fd) runs. Neither a failing
    close (OSError, breadcrumbed) nor a KeyboardInterrupt landing inside
    os.close can leave the committed batch buffered for replay.
    """
    if pid in _IN_JOURNAL_FLUSH:
        return
    if not _JOURNAL_BUFFER.get(pid):
        return
    _IN_JOURNAL_FLUSH.add(pid)
    try:
        p = _journal_path(pid)
        try:
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as e:
            _breadcrumb(f"journal mkdir failed: {type(e).__name__}: {e}")
            return
        try:
            with FileLock(_journal_flock_path(pid), timeout=SPOOL_LOCK_TIMEOUT):
                # Snapshot under the lock: exactly these envelopes are written
                # and exactly this prefix is retired afterwards.
                batch = list(_JOURNAL_BUFFER.get(pid) or ())
                if not batch:
                    return
                payload = b"".join(batch)
                # SPOOL-ROLLBACK-01: repair-or-fail-closed before appending.
                _repair_dirty_offset("journal", pid, p)
                fd = os.open(
                    str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600,
                )
                synced = False
                try:
                    st0 = os.fstat(fd)
                    orig_size = st0.st_size
                    try:
                        _write_all(fd, payload)
                        _sync_appended_data(fd)
                    except BaseException:
                        # N-P2-1: OSError AND KeyboardInterrupt/SystemExit
                        # roll back before propagating.
                        try:
                            os.ftruncate(fd, orig_size)
                            os.fsync(fd)
                        except BaseException as rollback_err:
                            # SPOOL-ROLLBACK-01: rollback failed → record the
                            # torn-tail offset (pinning the inode via the
                            # still-open fd) before re-raising.
                            _record_dirty_offset(
                                "journal", pid, fd, st0, orig_size,
                            )
                            if not isinstance(rollback_err, OSError):
                                # A newer interrupt during rollback wins.
                                raise
                        raise
                    # JOURNAL-CLOSE-REPLAY: the sync succeeded → the batch is
                    # durable. Retire ONLY the flushed prefix NOW, before the
                    # close in ``finally``; envelopes appended meanwhile stay
                    # buffered. Placed outside the rollback guard so a retired
                    # batch can never be truncated away.
                    if pid in _JOURNAL_BUFFER:
                        del _JOURNAL_BUFFER[pid][:len(batch)]
                    synced = True
                finally:
                    try:
                        os.close(fd)
                    except OSError as close_err:
                        if synced:
                            _breadcrumb(
                                f"journal close failed after sync pid={pid}: "
                                f"{type(close_err).__name__}: {close_err}; "
                                f"batch committed, not replayed"
                            )
                        else:
                            # The write/sync error is already propagating;
                            # the buffer is retained for the next attempt.
                            _breadcrumb(
                                f"journal close failed pid={pid}: "
                                f"{type(close_err).__name__}: {close_err}"
                            )
        except FileLockTimeout:
            _breadcrumb(f"journal flock timeout pid={pid}")
        except OSError as e:
            _breadcrumb(f"journal flush failed: {type(e).__name__}: {e}")
    finally:
        _IN_JOURNAL_FLUSH.discard(pid)


# QDSAA-FUNCAO-LONGA: protocolo de durabilidade atomica; separar altera invariantes de lock e recuperacao.
def spool_append(entry: Dict[str, Any]) -> None:
    """Write entry to per-PID spool with 4-tuple metadata + fsync.

    Stamps wall_ns, pid, spool_uuid, ordinal_within_file, record_id.
    Wraps spool write in begin/commit journal envelopes for crash
    forensics. Fail-open: any infra error writes a breadcrumb and
    returns silently.

    P1-1: acquires per-PID spool flock for the header-ensure + body
    append window so same-PID concurrent emit and signal-triggered drain
    don't race. Module-level _IN_SPOOL_APPEND latch lets signal handler
    detect a writer in progress and bail.

    P1-3: stamps `record_id` onto the spool entry so the drain Phase 5
    `op:"drained"` envelope can carry it for session-start reconciliation.

    SPOOL-ROLLBACK-01: a failed event write/fsync is rolled back with
    ftruncate + fsync. The write+sync window is guarded with BaseException,
    so a KeyboardInterrupt / SystemExit mid-write ALSO runs the rollback
    before it is re-raised. If the rollback itself fails, the pre-write
    offset is recorded (with the torn inode pinned by a dup'ed fd) and the
    next append repairs it (inside _ensure_spool_header, under this same
    flock) or aborts without writing on a torn line.

    The fd is closed separately AFTER the durable sync: a close error once
    the event is synced is breadcrumbed only; the commit envelope is still
    journaled and _LAST_APPEND_SUCCEEDED is still set.
    """
    global _IN_SPOOL_APPEND, _LAST_APPEND_SUCCEEDED
    _LAST_APPEND_SUCCEEDED = False
    try:
        pid = os.getpid()
        record_id = uuid.uuid4().hex
        spool_p = _spool_path(pid)
        # Per-PID spool flock — ADR-055-AMEND-1 §4 Phase 1: writers acquire
        # only their own spool's flock + journal's flock (never canonical).
        try:
            spool_flock = FileLock(
                _spool_flock_path(pid), timeout=SPOOL_LOCK_TIMEOUT,
            )
        except OSError as e:
            _breadcrumb(f"spool flock alloc failed: {type(e).__name__}: {e}")
            return
        try:
            with spool_flock:
                _IN_SPOOL_APPEND = True
                try:
                    # The body fsync below covers the new header on this same
                    # inode too. Do not acknowledge or journal a commit until
                    # that fsync succeeds. No event durability is deferred.
                    # SPOOL-ROLLBACK-01: this call also repairs any dirty
                    # spool offset first, or raises OSError (fail closed).
                    header = _ensure_spool_header(pid, sync_header=False)
                    # iter3-P1-1: isolate any unterminated final line from a
                    # prior crashed writer BEFORE we mint our ordinal so the
                    # new entry can't be silently lost via concatenation.
                    _ensure_spool_ready_for_append(pid)
                    spool_uuid = header["_spool_uuid"]
                    ordinal = _next_ordinal(pid)

                    stamped: Dict[str, Any] = dict(entry)
                    stamped.setdefault("wall_ns", time.time_ns())
                    stamped["pid"] = pid
                    stamped["spool_uuid"] = spool_uuid
                    stamped["ordinal_within_file"] = ordinal
                    # P1-3: carry record_id through the spool so Phase 5
                    # can emit op:"drained" with matching id.
                    stamped["record_id"] = record_id

                    try:
                        line_bytes = json.dumps(
                            stamped, separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode("utf-8") + b"\n"
                    except (TypeError, ValueError) as e:
                        _breadcrumb(
                            f"spool encode failed: {type(e).__name__}: {e}"
                        )
                        return

                    sha = hashlib.sha256(line_bytes).hexdigest()

                    _write_journal_envelope(
                        pid, record_id, spool_uuid, ordinal, sha, "begin",
                    )

                    synced = False
                    try:
                        fd = os.open(
                            str(spool_p),
                            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                            0o600,
                        )
                        try:
                            st0 = os.fstat(fd)
                            orig_size = st0.st_size
                            try:
                                _write_all(fd, line_bytes)
                                # GOV-01: the ONE sync of this append. It also
                                # covers a just-written header (same inode).
                                _sync_appended_data(fd)
                            except BaseException:
                                # SPOOL-ROLLBACK-01: OSError AND
                                # KeyboardInterrupt/SystemExit roll back
                                # before propagating.
                                try:
                                    os.ftruncate(fd, orig_size)
                                    os.fsync(fd)
                                except BaseException as rollback_err:
                                    # Rollback failed → record the torn-tail
                                    # offset and pin the inode; the next
                                    # append must repair or fail closed.
                                    _record_dirty_offset(
                                        "spool", pid, fd, st0, orig_size,
                                    )
                                    if not isinstance(rollback_err, OSError):
                                        # A newer interrupt during rollback
                                        # wins.
                                        raise
                                raise
                            synced = True
                        finally:
                            # Close separately: once synced, the event is
                            # durable and a close error must NOT turn the
                            # append into a failure.
                            try:
                                os.close(fd)
                            except OSError as close_err:
                                _breadcrumb(
                                    f"spool close failed pid={pid} "
                                    f"synced={synced}: "
                                    f"{type(close_err).__name__}: {close_err}"
                                )
                    except OSError as e:
                        _breadcrumb(
                            f"spool append failed: {type(e).__name__}: {e}"
                        )
                        return
                    if not synced:
                        return

                    _write_journal_envelope(
                        pid, record_id, spool_uuid, ordinal, sha, "commit",
                    )
                    _LAST_APPEND_SUCCEEDED = True
                finally:
                    _IN_SPOOL_APPEND = False
        except FileLockTimeout:
            _IN_SPOOL_APPEND = False
            _breadcrumb(f"spool flock timeout pid={pid}")
            return
    except Exception as e:  # fail-open invariant
        _IN_SPOOL_APPEND = False
        _breadcrumb(f"spool_append unexpected: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Drain trigger
# ---------------------------------------------------------------------------