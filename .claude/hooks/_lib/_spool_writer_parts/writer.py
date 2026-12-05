# PLAN-094 Wave A — spool_writer (canonical promotion of spool_writer_DRAFT.py)
"""Durable per-PID spool and journal writes for ADR-055-AMEND-1."""

from __future__ import annotations

import atexit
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
from _lib import runtime_paths as _runtime_paths  # noqa: E402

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


K_MAX = 100
K_TAIL_WINDOW = 200
SPOOL_HEADER_VERSION = 1
DRAIN_TRIGGER_SIZE = 100
DRAIN_TRIGGER_MTIME_MS = 100
STALE_SPOOL_TTL_DAYS = 7
SPOOL_LOCK_TIMEOUT = 2.5

# Mutate shared state in place. A dirty offset is the size before a failed write.
_DIRTY_SPOOL_OFFSET: Dict[int, int] = {}
_DIRTY_JOURNAL_OFFSET: Dict[int, int] = {}
_DIRTY_IDENTITY: Dict[Tuple[str, int], Tuple[int, int]] = {}
_DIRTY_PAYLOAD: Dict[Tuple[str, int], bytes] = {}
_DIRTY_OFFSETS: Dict[str, Dict[int, int]] = {
    "spool": _DIRTY_SPOOL_OFFSET,
    "journal": _DIRTY_JOURNAL_OFFSET,
}

# A live pin prevents inode-number reuse. Numeric equality alone is not proof.
_DIRTY_PINNED_FD: Dict[Tuple[str, int], int] = {}
_SPOOL_HEADER_IDENTITY: Dict[int, Tuple[int, int]] = {}
_SPOOL_HEADER_FD: Dict[int, int] = {}
_SPOOL_HEADER_RAW: Dict[int, bytes] = {}
_IN_JOURNAL_FLUSH: Set[int] = set()


__all__ = (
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
    '_DIRTY_PAYLOAD',
    '_DIRTY_OFFSETS',
    '_DIRTY_PINNED_FD',
    '_SPOOL_HEADER_IDENTITY',
    '_SPOOL_HEADER_FD',
    '_SPOOL_HEADER_RAW',
    '_IN_JOURNAL_FLUSH',
    '_stat_identity',
    '_close_spool_header_fd',
    '_pin_spool_header_fd',
    '_drop_spool_header_cache',
    '_close_pinned_fd',
    '_live_pinned_fd',
    '_record_dirty_offset',
    '_clear_dirty_offset',
    '_pread_compat',
    '_last_valid_newline',
    '_dirty_survivors',
    '_compact_mixed_tail',
    '_repair_pinned_tail',
    '_repair_dirty_offset',
    '_repair_ondisk_torn_tail',
)


def _stat_identity(st: Any) -> Tuple[int, int]:
    """Return (st_dev, st_ino), with (0, 0) denoting unknown identity."""
    return (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0))


def _close_spool_header_fd(pid: int) -> None:
    """Release the inode pin associated with a cached header."""
    hfd = _SPOOL_HEADER_FD.pop(pid, None)
    if hfd is not None:
        try:
            os.close(hfd)
        except OSError:
            pass


def _pin_spool_header_fd(pid: int, fd: int) -> None:
    """Pin the header inode if possible; an unpinned cache never hits."""
    _close_spool_header_fd(pid)
    if os.name == "nt":
        # Revalidate the header on the next append instead of blocking rotation.
        return
    try:
        _SPOOL_HEADER_FD[pid] = os.dup(fd)
    except OSError:
        pass


def _drop_spool_header_cache(pid: int) -> None:
    """Invalidate the header and ordinal state derived from it."""
    _SPOOL_HEADER_CACHE.pop(pid, None)
    _SPOOL_HEADER_RAW.pop(pid, None)
    _SPOOL_HEADER_IDENTITY.pop(pid, None)
    _ORDINAL_COUNTER.pop(pid, None)
    _close_spool_header_fd(pid)


def _close_pinned_fd(kind: str, pid: int) -> None:
    """Release the descriptor held for a dirty offset."""
    pinned_fd = _DIRTY_PINNED_FD.pop((kind, pid), None)
    if pinned_fd is not None:
        try:
            os.close(pinned_fd)
        except OSError:
            pass


def _live_pinned_fd(
    kind: str, pid: int, identity: Optional[Tuple[int, int]] = None,
) -> Optional[int]:
    """Return the dirty pin only if live and consistent with any known identity."""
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
    kind: str, pid: int, fd: Optional[int], st: Any, orig_size: int, payload: bytes = b"",
) -> bool:
    """Record a failed rollback. True transfers ownership of fd to the dirty pin."""
    key = (kind, pid)
    _close_pinned_fd(kind, pid)
    retained = False
    # On Windows even the original fd would block unlink. Leave the marker
    # unpinned; numeric identity alone must not authorize a later truncation.
    if fd is not None and os.name != "nt":
        try:
            _DIRTY_PINNED_FD[key] = os.dup(fd)
        except OSError:
            # Even at the descriptor limit we already own a pin on the torn inode.
            _DIRTY_PINNED_FD[key] = fd
            retained = True
    _DIRTY_IDENTITY[key] = _stat_identity(st)
    _DIRTY_PAYLOAD[key] = payload
    _DIRTY_OFFSETS[kind][pid] = orig_size
    _breadcrumb(
        f"{kind} rollback ftruncate failed pid={pid}: "
        f"dirty_offset={orig_size} recorded pinned={key in _DIRTY_PINNED_FD}; "
        f"repair required before next write"
    )
    return retained


def _clear_dirty_offset(kind: str, pid: int) -> None:
    """Forget a dirty marker and release its inode pin."""
    _DIRTY_OFFSETS[kind].pop(pid, None)
    _DIRTY_IDENTITY.pop((kind, pid), None)
    _DIRTY_PAYLOAD.pop((kind, pid), None)
    _close_pinned_fd(kind, pid)


def _pread_compat(fd: int, n: int, offset: int) -> bytes:
    """Positional read; callers hold the flock when using the seek fallback."""
    pread = getattr(os, "pread", None)
    if pread is not None:
        return pread(fd, n, offset)
    saved = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, n)
    finally:
        os.lseek(fd, saved, os.SEEK_SET)


def _last_valid_newline(fd: int, start: int, end: int) -> int:
    """Return the boundary after the last LF, or start for a wholly torn suffix."""
    while end > start:
        pos = max(start, end - 4096)
        chunk = _pread_compat(fd, end - pos, pos)
        if len(chunk) != end - pos:
            raise OSError("short read inspecting on-disk tail")
        last = chunk.rfind(b"\n")
        if last >= 0:
            return pos + last + 1
        end = pos
    return start


def _dirty_survivors(
    fd: int, start: int, end: int, payload: bytes,
) -> Iterable[Tuple[int, bytes]]:
    """Yield the original wire bytes of complete independent records only."""
    def envelope_key(env: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        op = env.get("op") or env.get("kind") or env.get("event_type")
        rid = env.get("record_id")
        return (op, rid) if isinstance(op, str) and isinstance(rid, str) else None

    failed_ops = set()
    for raw in payload.split(b"\n"):
        if raw:
            key = envelope_key(json.loads(raw))
            if key is not None:
                failed_ops.add(key)
    pending = bytearray()
    line_start = start
    while start < end:
        chunk = _pread_compat(fd, min(65536, end - start), start)
        if not chunk:
            raise OSError("unexpected EOF reading dirty tail")
        start += len(chunk)
        parts = chunk.split(b"\n")
        for part in parts[:-1]:
            pending.extend(part)
            line = bytes(pending) + b"\n"
            pending.clear()
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                obj = None
            if isinstance(obj, dict) and line != payload:
                if envelope_key(obj) not in failed_ops:
                    yield line_start, line
            line_start += len(line)
        pending.extend(parts[-1])


def _compact_mixed_tail(
    path: Path, fd: int, prefix_end: int, first: bytes, rest: Iterable[Tuple[int, bytes]],
) -> None:
    """A hole before a survivor cannot be fixed by truncation. Stage before publishing."""
    from tempfile import NamedTemporaryFile

    st = os.fstat(fd)
    if st.st_nlink != 1:
        raise OSError("cannot atomically compact an ambiguously named dirty inode")
    # The pinned original may now have a rotated name. Never replace a different inode.
    def matches(candidate: Path) -> bool:
        try:
            return os.path.samestat(st, candidate.lstat())
        except FileNotFoundError:
            return False

    target = path if matches(path) else next((p for p in path.parent.iterdir() if matches(p)), None)
    if target is None:
        raise OSError("cannot identify rotated dirty inode for atomic compaction")
    staged = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".spool-repair-", delete=False) as out:
            staged = out.name
            pos = 0
            while pos < prefix_end:
                data = _pread_compat(fd, min(65536, prefix_end - pos), pos)
                if not data:
                    raise OSError("unexpected EOF copying rollback prefix")
                out.write(data)
                pos += len(data)
            out.write(first)
            for _, line in rest:
                out.write(line)
            out.flush()
            os.fsync(out.fileno())
        if not matches(target) or os.fstat(fd).st_size != st.st_size:
            raise OSError("dirty inode changed during compaction")
        os.replace(staged, target)
        staged = None
    finally:
        if staged is not None:
            try:
                os.unlink(staged)
            except FileNotFoundError:
                pass


def _repair_pinned_tail(kind: str, pid: int, path: Path, fd: int, dirty: int) -> None:
    size = os.fstat(fd).st_size
    if size < dirty:
        raise OSError(f"dirty-offset underrun: size={size} < offset={dirty}; refusing to repair")
    end = _last_valid_newline(fd, dirty, size)
    survivors = iter(_dirty_survivors(fd, dirty, end, _DIRTY_PAYLOAD.get((kind, pid), b"")))
    cut = dirty
    for pos, line in survivors:
        if pos != cut:
            _compact_mixed_tail(path, fd, cut, line, survivors)
            return
        cut += len(line)
    if cut < size:
        os.ftruncate(fd, cut)
    os.fsync(fd)  # Required even at exact length after a failed rollback sync.
    if cut > dirty:
        _breadcrumb(f"{kind} dirty-offset preserved valid records pid={pid} offset={dirty}")


def _repair_dirty_offset(kind: str, pid: int, path: Path) -> None:
    """Under the flock, repair the pinned file or fail closed without appending."""
    import errno

    dirty = _DIRTY_OFFSETS[kind].get(pid)
    if dirty is None:
        _clear_dirty_offset(kind, pid)
        return
    identity = _DIRTY_IDENTITY.get((kind, pid))
    fd = None
    try:
        try:
            fd = os.open(str(path), os.O_RDWR)
        except FileNotFoundError:
            pass
        pfd = _live_pinned_fd(kind, pid)
        st = None if fd is None else os.fstat(fd)
        if pfd is None:
            # Inequality can prove replacement; equality cannot authorize truncation.
            if st is not None and (identity in (None, (0, 0)) or _stat_identity(st) in ((0, 0), identity)):
                raise OSError(errno.EIO, "unpinned dirty offset: refusing truncation")
            replaced = True
        else:
            if identity in (None, (0, 0)) or (st is not None and _stat_identity(st) == (0, 0)):
                raise OSError(errno.EIO, "dirty identity unknown; refusing to truncate")
            pinned = os.fstat(pfd)
            replaced = st is None or not os.path.samestat(st, pinned)
            if not replaced:
                _repair_pinned_tail(kind, pid, path, fd, dirty)
            elif pinned.st_nlink:
                _repair_pinned_tail(kind, pid, path, pfd, dirty)
    except OSError as e:
        _breadcrumb(
            f"{kind} dirty-offset repair failed pid={pid} "
            f"offset={dirty}: {type(e).__name__}: {e}; failing closed"
        )
        raise
    finally:
        if fd is not None:
            os.close(fd)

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


def _repair_ondisk_torn_tail(kind: str, pid: int, path: Path) -> None:
    """Under the flock, remove an unterminated suffix left by another writer."""
    if pid in _DIRTY_OFFSETS[kind]:
        return
    try:
        fd = os.open(str(path), os.O_RDWR)
    except FileNotFoundError:
        return
    try:
        size = os.fstat(fd).st_size
        cut = _last_valid_newline(fd, 0, size)
        if cut != size:
            os.ftruncate(fd, cut)
            os.fsync(fd)
            _breadcrumb(f"{kind} on-disk torn tail repaired pid={pid} size={size} cut={cut}")
    finally:
        os.close(fd)


# QDSAA-FUNCAO-LONGA: protocolo de durabilidade atomica; separar altera invariantes de lock e recuperacao.
def _ensure_spool_header(
    pid: int, _retry_depth: int = 0, *, sync_header: bool = True,
) -> Dict[str, Any]:
    """Return a validated or newly written header. Only spool_append may defer its sync."""
    spool_p = _spool_path(pid)
    _repair_dirty_offset("spool", pid, spool_p)

    header = _SPOOL_HEADER_CACHE.get(pid)
    if header is not None:
        hfd = _SPOOL_HEADER_FD.get(pid)
        raw = _SPOOL_HEADER_RAW.get(pid)
        if hfd is not None and raw:
            try:
                st_cached = spool_p.stat()
                if (
                    st_cached.st_size >= len(raw)
                    and _stat_identity(st_cached) != (0, 0)
                    and os.path.samestat(st_cached, os.fstat(hfd))
                ):
                    with open(str(spool_p), "rb") as fh:
                        if os.path.samestat(st_cached, os.fstat(fh.fileno())) and fh.read(len(raw)) == raw:
                            return header
            except FileNotFoundError:
                pass
        _drop_spool_header_cache(pid)

    try:
        st = spool_p.stat()
    except FileNotFoundError:
        st = None
    if st is not None and st.st_size > 0:
        with spool_p.open("rb") as fh:
            first = fh.readline()
            st_read = os.fstat(fh.fileno())
            try:
                existing: Any = json.loads(first.decode("utf-8"))
            except (ValueError, RecursionError) as e:
                _breadcrumb(
                    f"existing spool header unparsable pid={pid}: "
                    f"{type(e).__name__}: {e}"
                )
            else:
                if _validate_spool_header_strict(existing):
                    _ORDINAL_COUNTER[pid] = _recover_ordinal_counter(spool_p)
                    _pin_spool_header_fd(pid, fh.fileno())
                    _SPOOL_HEADER_IDENTITY[pid] = _stat_identity(st_read)
                    _SPOOL_HEADER_RAW[pid] = first
                    _SPOOL_HEADER_CACHE[pid] = existing
                    return existing
        # Only malformed content reaches here; inspection I/O errors propagate.
        _drop_spool_header_cache(pid)
        if not _quarantine_corrupt_active_spool(spool_p, pid):
            if _retry_depth >= 1:
                raise _SpoolHeaderUnrecoverable(
                    f"pid={pid}: quarantine of corrupt active spool "
                    f"failed after {_retry_depth + 1} attempt(s); aborting append fail-open"
                )
            return _ensure_spool_header(
                pid, _retry_depth=_retry_depth + 1, sync_header=sync_header,
            )

    header = {
        "_spool_header": True,
        "_spool_uuid": secrets.token_hex(8),
        "_pid": pid,
        "_created_wall_ns": time.time_ns(),
        "_created_monotonic_ns": time.monotonic_ns(),
        "_version": SPOOL_HEADER_VERSION,
        "_origin": _origin_for_new_spool(),
    }
    spool_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    needs_header = (not spool_p.exists()) or spool_p.stat().st_size == 0
    if needs_header:
        line = json.dumps(header, separators=(",", ":"), ensure_ascii=False) + "\n"
        encoded = line.encode("utf-8")
        retained_fd = False
        header_written = False
        fd = os.open(str(spool_p), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            st0 = os.fstat(fd)
            orig_size = st0.st_size
            # The fd, not the earlier path stat, decides whether we may write.
            if orig_size == 0:
                try:
                    _write_all(fd, encoded)
                    if sync_header:
                        os.fsync(fd)
                except BaseException:
                    try:
                        os.ftruncate(fd, orig_size)
                        os.fsync(fd)
                    except BaseException as rollback_err:
                        retained_fd = _record_dirty_offset("spool", pid, fd, st0, orig_size, encoded)
                        if not isinstance(rollback_err, OSError):
                            raise
                    raise
                _pin_spool_header_fd(pid, fd)
                _SPOOL_HEADER_IDENTITY[pid] = _stat_identity(st0)
                _SPOOL_HEADER_RAW[pid] = encoded
                _SPOOL_HEADER_CACHE[pid] = header
                header_written = True
        finally:
            if not retained_fd:
                try:
                    os.close(fd)
                except OSError as e:
                    if not header_written:
                        raise
                    _breadcrumb(f"spool header close failed after write pid={pid}: {type(e).__name__}: {e}")
        if header_written:
            _ORDINAL_COUNTER.setdefault(pid, 0)
            return header

    # Either size check can discover another header. Never return the unwritten one.
    _drop_spool_header_cache(pid)
    if _retry_depth < 1:
        return _ensure_spool_header(pid, _retry_depth=_retry_depth + 1, sync_header=sync_header)
    raise _SpoolHeaderUnrecoverable(f"pid={pid}: spool became nonempty before header write")


def _next_ordinal(pid: int) -> int:
    """Return the next strictly monotonic ordinal for this spool."""
    n = _ORDINAL_COUNTER.get(pid, 0)
    _ORDINAL_COUNTER[pid] = n + 1
    return n


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte under the caller's flock, or raise before acknowledgement."""
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        written = os.write(fd, view[offset:])
        if written <= 0:
            raise OSError("short write: 0 bytes written")
        offset += written


def _sync_appended_data(fd: int) -> None:
    """Sync the data and new file size once, honoring a wrapped os.fsync."""
    full_sync = os.fsync
    data_sync = getattr(os, "fdatasync", None)
    if data_sync is None or type(full_sync) is not type(len):
        full_sync(fd)
        return
    data_sync(fd)


def _ensure_spool_ready_for_append(pid: int) -> None:
    """Under the spool flock, isolate an unterminated final line before appending."""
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
        _breadcrumb(f"spool partial-final-line isolated pid={pid} size={st.st_size}")
    except OSError as e:
        _breadcrumb(f"spool ready-for-append check failed pid={pid}: {type(e).__name__}: {e}")
        raise


def _sha256_of_canonical_json(entry_clean: Dict[str, Any]) -> str:
    """Hash the canonical entry without internal drain metadata or hmac."""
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
    """Buffer an envelope and trigger an amortized flush at the batch threshold."""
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
    """Flush one prefix under the journal flock; reentrant arrivals stay buffered."""
    if pid in _IN_JOURNAL_FLUSH or not _JOURNAL_BUFFER.get(pid):
        return
    try:
        _IN_JOURNAL_FLUSH.add(pid)
        p = _journal_path(pid)
        try:
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as e:
            _breadcrumb(f"journal mkdir failed: {type(e).__name__}: {e}")
            return
        try:
            with FileLock(_journal_flock_path(pid), timeout=SPOOL_LOCK_TIMEOUT):
                batch = list(_JOURNAL_BUFFER.get(pid) or ())
                if not batch:
                    return
                payload = b"".join(batch)
                _repair_dirty_offset("journal", pid, p)
                _repair_ondisk_torn_tail("journal", pid, p)
                synced = False
                retired = False
                retained_fd = False
                fd = os.open(str(p), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    st0 = os.fstat(fd)
                    orig_size = st0.st_size
                    try:
                        _write_all(fd, payload)
                        _sync_appended_data(fd)
                        synced = True
                        if pid in _JOURNAL_BUFFER:
                            del _JOURNAL_BUFFER[pid][:len(batch)]
                        retired = True
                    except BaseException:
                        if not synced:
                            try:
                                os.ftruncate(fd, orig_size)
                                os.fsync(fd)
                            except BaseException as rollback_err:
                                retained_fd = _record_dirty_offset("journal", pid, fd, st0, orig_size, payload)
                                if not isinstance(rollback_err, OSError):
                                    raise
                        elif not retired:
                            # An interrupt after del but before the flag must not
                            # also retire envelopes appended during this flush.
                            rest = _JOURNAL_BUFFER.get(pid)
                            retired = not rest or rest[0] is not batch[0]
                        raise
                    finally:
                        if synced and not retired and pid in _JOURNAL_BUFFER:
                            del _JOURNAL_BUFFER[pid][:len(batch)]
                            retired = True
                finally:
                    if not retained_fd:
                        try:
                            os.close(fd)
                        except OSError as close_err:
                            if synced:
                                _breadcrumb(
                                    f"journal close failed after sync pid={pid}: "
                                    f"{type(close_err).__name__}: {close_err}; batch committed, not replayed"
                                )
                            else:
                                _breadcrumb(
                                    f"journal close failed pid={pid}: {type(close_err).__name__}: {close_err}"
                                )
        except FileLockTimeout:
            _breadcrumb(f"journal flock timeout pid={pid}")
        except OSError as e:
            _breadcrumb(f"journal flush failed: {type(e).__name__}: {e}")
    finally:
        _IN_JOURNAL_FLUSH.discard(pid)


# QDSAA-FUNCAO-LONGA: protocolo de durabilidade atomica; separar altera invariantes de lock e recuperacao.
def spool_append(entry: Dict[str, Any]) -> None:
    """Append a stamped event under the spool flock, journaling commit only after sync."""
    global _IN_SPOOL_APPEND, _LAST_APPEND_SUCCEEDED
    _LAST_APPEND_SUCCEEDED = False
    completed = False
    try:
        pid = os.getpid()
        record_id = uuid.uuid4().hex
        spool_p = _spool_path(pid)
        try:
            spool_flock = FileLock(_spool_flock_path(pid), timeout=SPOOL_LOCK_TIMEOUT)
        except OSError as e:
            _breadcrumb(f"spool flock alloc failed: {type(e).__name__}: {e}")
            return
        try:
            with spool_flock:
                _IN_SPOOL_APPEND = True
                try:
                    # The first event's sync also persists the header on the same inode.
                    header = _ensure_spool_header(pid, sync_header=False)
                    _ensure_spool_ready_for_append(pid)
                    spool_uuid = header["_spool_uuid"]
                    ordinal = _next_ordinal(pid)
                    stamped: Dict[str, Any] = dict(entry)
                    stamped.setdefault("wall_ns", time.time_ns())
                    stamped["pid"] = pid
                    stamped["spool_uuid"] = spool_uuid
                    stamped["ordinal_within_file"] = ordinal
                    stamped["record_id"] = record_id
                    try:
                        line_bytes = json.dumps(
                            stamped, separators=(",", ":"), ensure_ascii=False,
                        ).encode("utf-8") + b"\n"
                    except (TypeError, ValueError) as e:
                        _breadcrumb(f"spool encode failed: {type(e).__name__}: {e}")
                        return

                    sha = hashlib.sha256(line_bytes).hexdigest()
                    _write_journal_envelope(pid, record_id, spool_uuid, ordinal, sha, "begin")
                    synced = False
                    retained_fd = False
                    try:
                        fd = os.open(str(spool_p), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
                        try:
                            st0 = os.fstat(fd)
                            orig_size = st0.st_size
                            try:
                                _write_all(fd, line_bytes)
                                _sync_appended_data(fd)
                            except BaseException:
                                try:
                                    os.ftruncate(fd, orig_size)
                                    os.fsync(fd)
                                except BaseException as rollback_err:
                                    retained_fd = _record_dirty_offset("spool", pid, fd, st0, orig_size, line_bytes)
                                    if not isinstance(rollback_err, OSError):
                                        raise
                                raise
                            synced = True
                        finally:
                            if not retained_fd:
                                try:
                                    os.close(fd)
                                except OSError as close_err:
                                    _breadcrumb(
                                        f"spool close failed pid={pid} synced={synced}: "
                                        f"{type(close_err).__name__}: {close_err}"
                                    )
                    except OSError as e:
                        _breadcrumb(f"spool append failed: {type(e).__name__}: {e}")
                        return
                    if not synced:
                        return
                    _write_journal_envelope(pid, record_id, spool_uuid, ordinal, sha, "commit")
                    completed = True
                finally:
                    _IN_SPOOL_APPEND = False
        except FileLockTimeout:
            _IN_SPOOL_APPEND = False
            _breadcrumb(f"spool flock timeout pid={pid}")
            return
    except Exception as e:  # fail-open invariant
        _IN_SPOOL_APPEND = False
        _breadcrumb(f"spool_append unexpected: {type(e).__name__}: {e}")
    finally:
        _LAST_APPEND_SUCCEEDED = completed
