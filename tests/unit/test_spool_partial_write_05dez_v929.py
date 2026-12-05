import copy
import errno
import json
import linecache
import os
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".claude/hooks"))
try:
    import _lib.spool_writer as writer
    import _lib._spool_writer_parts.writer as impl
finally:
    sys.path.pop(0)


class Disk:
    """Observe real files; a short write changes both the return value and the file."""

    def __init__(self, root):
        self.root = root
        self.write = os.write
        self.flushing = False
        self.fault = None
        self.stall = False
        self.interrupt = False
        self.skip = 0
        self.accepted = []
        self.paths = {}
        self.header = None

    def observe_write(self, fd, data):
        stream = "journal" if self.flushing else "spool"
        if stream not in self.paths:
            stat = os.fstat(fd)
            matches = [
                path for path in self.root.rglob("*")
                if path.is_file() and os.path.samestat(path.stat(), stat)
            ]
            assert len(matches) == 1, f"Expected one isolated {stream} file"
            self.paths[stream] = matches[0]
        if stream == "spool" and self.header is None:
            self.header = bytes(data)
        if stream == self.fault:
            if self.skip:
                self.skip -= 1
            elif not self.accepted:
                assert len(data) > 7
                count = self.write(fd, data[:7])
                self.accepted.append(count)
                return count
            elif self.interrupt:
                self.fault = None
                raise KeyboardInterrupt("interrupted partial write")
            elif self.stall:
                self.accepted.append(0)
                return 0
        return self.write(fd, data)

    def inject(self, stream, *, stall=False, interrupt=False, skip=0):
        self.accepted.clear()
        self.fault = stream
        self.stall = stall
        self.interrupt = interrupt
        self.skip = skip


def clear_disk_state():
    # The facade re-exports mutable tables. Clear in place and close each owned fd once.
    fds = set()
    for module in (writer, impl):
        for name in ("_SPOOL_HEADER_FD", "_DIRTY_PINNED_FD"):
            table = getattr(module, name, None)
            if table is not None:
                fds.update(fd for fd in table.values() if isinstance(fd, int) and fd >= 0)
                table.clear()
        for name in ("_SPOOL_HEADER_RAW", "_DIRTY_IDENTITY", "_DIRTY_PAYLOAD", "_DIRTY_SPOOL_OFFSET", "_DIRTY_JOURNAL_OFFSET"):
            table = getattr(module, name, None)
            if table is not None:
                table.clear()
    for fd in fds:
        try:
            os.close(fd)
        except OSError as exc:
            if exc.errno != errno.EBADF:
                raise


@pytest.fixture
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr(writer, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(writer, "_errors_path", lambda: tmp_path / "errors.jsonl")
    for name in ("_JOURNAL_BUFFER", "_SPOOL_HEADER_CACHE", "_ORDINAL_COUNTER"):
        isolated = copy.copy(getattr(writer, name))
        if hasattr(isolated, "clear"):
            isolated.clear()
        else:
            isolated = type(isolated)()
        monkeypatch.setattr(writer, name, isolated)

    observed = Disk(tmp_path)
    flush = writer._flush_journal_buffer

    def tracked_flush(pid):
        previous = observed.flushing
        observed.flushing = True
        try:
            return flush(pid)
        finally:
            observed.flushing = previous

    monkeypatch.setattr(writer, "_flush_journal_buffer", tracked_flush)
    monkeypatch.setattr(writer.os, "write", observed.observe_write)
    clear_disk_state()
    try:
        yield observed
    finally:
        clear_disk_state()


def append(marker):
    entry = {"event": marker, "pid": os.getpid()}
    try:
        writer.spool_append(entry)
    except (OSError, RuntimeError):
        return False
    return bool(writer._LAST_APPEND_SUCCEEDED)


def queue_journal_event(monkeypatch, marker):
    # Batch both envelopes regardless of the repository's automatic flush threshold.
    with monkeypatch.context() as pending:
        pending.setattr(writer, "_flush_journal_buffer", lambda pid: None)
        assert append(marker)


def flush_under_fault(pid):
    # Some writers report I/O failures instead of raising; verify disk state in either case.
    try:
        writer._flush_journal_buffer(pid)
    except (OSError, RuntimeError):
        pass


def parse_records(raw):
    """Require complete JSONL framing, counting neither blank nor torn lines as valid."""
    if not raw:
        return []
    assert raw.endswith(b"\n"), "Incomplete JSONL record"
    rows = [json.loads(line) for line in raw[:-1].split(b"\n")]
    assert all(isinstance(row, dict) for row in rows)
    return rows


def records(path):
    return parse_records(path.read_bytes())


def assert_spool(disk, marker):
    path = disk.paths["spool"]
    with path.open("rb") as reopened:
        assert reopened.readline() == disk.header
    header, event = records(path)
    assert header == json.loads(disk.header)
    assert header
    assert json.dumps(marker) in json.dumps(event)


def assert_pairs(journal, events):
    assert len(journal) == 2 * len(events)
    ids = set()
    for index, event in enumerate(events):
        begin, commit = journal[2 * index:2 * index + 2]
        assert [row.get("op", row.get("operation")) for row in (begin, commit)] == ["begin", "commit"]
        record_id = begin["record_id"]
        assert isinstance(record_id, str) and record_id.strip()
        assert record_id == event["record_id"]
        assert record_id not in ids
        ids.add(record_id)
        for field in ("record_id", "spool_uuid", "ordinal_within_file", "sha256_of_line"):
            assert begin[field] == commit[field]


def assert_journal(disk, *, prefix=b""):
    raw = disk.paths["journal"].read_bytes()
    assert raw.startswith(prefix)
    _, event = records(disk.paths["spool"])
    assert_pairs(parse_records(raw[len(prefix):]), [event])


def test_control_normal_disk(disk):
    assert append("control-event")
    writer._flush_journal_buffer(os.getpid())
    assert_spool(disk, "control-event")
    assert_journal(disk)


def test_header_short_write_completes_valid_spool(disk):
    disk.inject("spool")
    assert append("recovered-event")
    assert disk.accepted == [7]
    writer._flush_journal_buffer(os.getpid())
    assert_spool(disk, "recovered-event")
    assert_journal(disk)


def test_header_short_write_then_stall_rolls_back(disk):
    disk.inject("spool", stall=True)
    assert not append("rejected-event")
    assert disk.accepted == [7, 0]
    path = disk.paths["spool"]
    assert not path.exists() or path.read_bytes() == b""
    assert not writer._SPOOL_HEADER_CACHE

    disk.fault = None
    disk.header = None
    assert append("retry-event")
    assert_spool(disk, "retry-event")


def test_journal_short_write_stall_and_retry_preserves_begin_commit(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "journal-event")
    disk.inject("journal", stall=True)
    flush_under_fault(pid)
    assert disk.accepted == [7, 0]

    disk.fault = None
    writer._flush_journal_buffer(pid)
    assert_journal(disk)
    assert_spool(disk, "journal-event")


@pytest.mark.parametrize("blocked_retry", [False, True], ids=["truncate-recovers", "retry-still-blocked"])
def test_journal_failed_rollback_repairs_prefix_before_replay(disk, monkeypatch, blocked_retry):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "rollback-event")
    disk.inject("journal", stall=True)
    rollback_offsets = []

    def fail_truncate(fd, length):
        assert os.path.samestat(os.fstat(fd), disk.paths["journal"].stat())
        rollback_offsets.append(length)
        raise OSError(errno.EIO, "Injected journal truncate failure")

    with monkeypatch.context() as broken:
        broken.setattr(writer.os, "ftruncate", fail_truncate)
        flush_under_fault(pid)
        assert disk.accepted == [7, 0]
        assert 0 in rollback_offsets, "Expected rollback to the empty journal boundary"
        path = disk.paths["journal"]
        prefix = path.read_bytes()
        assert len(prefix) == 7 and b"\n" not in prefix

        disk.fault = None
        if blocked_retry:
            flush_under_fault(pid)
            assert path.read_bytes() == prefix, "Retry appended behind an unrepaired prefix"

    writer._flush_journal_buffer(pid)
    assert_journal(disk)
    assert_spool(disk, "rollback-event")


def is_journal_fd(disk, fd):
    path = disk.paths.get("journal")
    return path is not None and os.path.samestat(os.fstat(fd), path.stat())


def test_journal_close_error_after_fsync_does_not_replay(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "close-error")
    fsync, close = os.fsync, os.close
    synced = set()
    failed = []

    def track_sync(fd):
        fsync(fd)
        if is_journal_fd(disk, fd):
            synced.add(fd)

    def fail_synced_close(fd):
        close(fd)
        if fd in synced:
            synced.remove(fd)
            failed.append(fd)
            raise OSError(errno.EIO, "close failed")

    with monkeypatch.context() as broken:
        broken.setattr(writer.os, "fsync", track_sync)
        broken.setattr(writer.os, "close", fail_synced_close)
        flush_under_fault(pid)

    assert failed, "Expected a close failure after a successful journal fsync"
    assert_journal(disk)
    writer._flush_journal_buffer(pid)
    assert_journal(disk)


def test_post_fsync_keyboard_interrupt_does_not_replay_journal(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "interrupt-after-sync")
    fsync = os.fsync
    synced = []
    interrupted = []

    def track_sync(fd):
        fsync(fd)
        if is_journal_fd(disk, fd):
            synced.append(fd)

    def trace(frame, event, arg):
        if event == "line" and not interrupted and "_JOURNAL_BUFFER" in frame.f_code.co_names:
            source = linecache.getline(frame.f_code.co_filename, frame.f_lineno)
            if source.lstrip().startswith("del _JOURNAL_BUFFER"):
                assert synced, "Interrupted dequeue before journal fsync"
                interrupted.append(frame.f_lineno)
                raise KeyboardInterrupt("interrupt before synced batch deletion")
        return trace

    with monkeypatch.context() as patched:
        patched.setattr(writer.os, "fsync", track_sync)
        previous = sys.gettrace()
        try:
            sys.settrace(trace)
            writer._flush_journal_buffer(pid)
        except KeyboardInterrupt:
            pass
        finally:
            sys.settrace(previous)

    assert len(interrupted) == 1
    assert_journal(disk)
    committed = disk.paths["journal"].read_bytes()
    writer._flush_journal_buffer(pid)
    assert disk.paths["journal"].read_bytes() == committed
    assert_journal(disk)


def test_rollback_fsync_failure_blocks_retry_even_at_exact_length(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "rollback-sync-error")
    disk.inject("journal", stall=True)
    fsync = os.fsync
    failed_sizes = []
    retry_writes = []

    def fail_journal_sync(fd):
        if is_journal_fd(disk, fd):
            failed_sizes.append(os.fstat(fd).st_size)
            raise OSError(errno.EIO, "rollback fsync failed")
        return fsync(fd)

    def track_retry_write(fd, data):
        if is_journal_fd(disk, fd):
            retry_writes.append(len(data))
        return disk.observe_write(fd, data)

    with monkeypatch.context() as broken:
        broken.setattr(writer.os, "fsync", fail_journal_sync)
        flush_under_fault(pid)
        assert disk.accepted == [7, 0]
        assert 0 in failed_sizes, "Expected failed fsync after truncation to zero"
        assert disk.paths["journal"].read_bytes() == b""
        assert writer._DIRTY_JOURNAL_OFFSET[pid] == 0

        disk.fault = None
        broken.setattr(writer.os, "write", track_retry_write)
        flush_under_fault(pid)
        assert not retry_writes, "Matching length alone does not make rollback durable"
        assert writer._DIRTY_JOURNAL_OFFSET[pid] == 0
        assert disk.paths["journal"].read_bytes() == b""

    writer._flush_journal_buffer(pid)
    assert_journal(disk)
    assert pid not in writer._DIRTY_JOURNAL_OFFSET


def test_unknown_zero_identity_does_not_truncate_replacement(disk, monkeypatch):
    pid = os.getpid()
    key = ("journal", pid)
    queue_journal_event(monkeypatch, "discover-journal")
    writer._flush_journal_buffer(pid)
    queue_journal_event(monkeypatch, "pending-on-replacement")

    path = disk.paths["journal"]
    original = path.read_bytes()
    with path.open("r+b") as journal:
        pin = os.dup(journal.fileno())
        writer._DIRTY_PINNED_FD[key] = pin
    writer._DIRTY_IDENTITY[key] = (0, 0)
    writer._DIRTY_JOURNAL_OFFSET[pid] = 0

    rotated = path.with_name("original.journal")
    path.rename(rotated)
    untouched = b'{"replacement":true}\n'
    path.write_bytes(untouched)
    assert os.path.samestat(os.fstat(pin), rotated.stat())
    assert not os.path.samestat(os.fstat(pin), path.stat())

    flush_under_fault(pid)
    assert path.read_bytes() == untouched, "Unknown identity authorized truncation or append"
    assert rotated.read_bytes() == original
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == 0


def leave_dirty_journal(disk, monkeypatch, boundary, *, fail_dup=False):
    pid = os.getpid()
    disk.inject("journal", stall=True)
    truncate_attempts = []
    dup_attempts = []

    def reject_truncate(fd, length):
        assert is_journal_fd(disk, fd)
        truncate_attempts.append(length)
        raise OSError(errno.EIO, "journal rollback failed")

    def reject_dup(fd):
        assert is_journal_fd(disk, fd)
        dup_attempts.append(fd)
        raise OSError(errno.EMFILE, "too many open files")

    with monkeypatch.context() as broken:
        broken.setattr(writer.os, "ftruncate", reject_truncate)
        if fail_dup:
            broken.setattr(writer.os, "dup", reject_dup)
        flush_under_fault(pid)

    disk.fault = None
    assert disk.accepted == [7, 0]
    assert boundary in truncate_attempts
    if fail_dup:
        assert dup_attempts, "Expected rollback to attempt to pin the journal fd"
        retained = writer._DIRTY_PINNED_FD[("journal", pid)]
        assert retained in dup_attempts and is_journal_fd(disk, retained)
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == boundary
    path = disk.paths["journal"]
    assert path.stat().st_size == boundary + 7
    return path


def test_unpinned_os_dup_failure_refuses_truncation(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "retained-fd-event")
    path = leave_dirty_journal(disk, monkeypatch, 0, fail_dup=True)
    rotated = path.with_name("rotated.journal")
    path.rename(rotated)
    untouched = b'{"replacement":"untouched"}\n'
    path.write_bytes(untouched)
    truncate = os.ftruncate

    def guard_replacement(fd, length):
        assert not is_journal_fd(disk, fd), "Rollback must use the retained original fd"
        return truncate(fd, length)

    with monkeypatch.context() as retry:
        retry.setattr(writer.os, "ftruncate", guard_replacement)
        writer._flush_journal_buffer(pid)

    assert rotated.read_bytes() == b""
    assert_journal(disk, prefix=untouched)
    assert pid not in writer._DIRTY_JOURNAL_OFFSET
    assert ("journal", pid) not in writer._DIRTY_PINNED_FD


def test_dup_failure_same_inode_recovers_without_wedge(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "same-inode-retry")
    path = leave_dirty_journal(disk, monkeypatch, 0, fail_dup=True)
    before = path.stat()

    writer._flush_journal_buffer(pid)
    assert os.path.samestat(before, path.stat())
    assert_journal(disk)
    assert_spool(disk, "same-inode-retry")
    assert pid not in writer._DIRTY_JOURNAL_OFFSET
    assert ("journal", pid) not in writer._DIRTY_PINNED_FD


def test_genuinely_unpinned_dirty_offset_fails_closed(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "discover-unpinned-path")
    writer._flush_journal_buffer(pid)
    queue_journal_event(monkeypatch, "pending-unpinned")
    path = disk.paths["journal"]
    torn = b'{"op":"'
    path.write_bytes(torn)
    st = path.stat()
    writer._record_dirty_offset("journal", pid, None, st, 0)
    key = ("journal", pid)
    assert writer._DIRTY_IDENTITY[key] == (st.st_dev, st.st_ino)
    assert writer._DIRTY_PINNED_FD.get(key) in (None, -1)

    flush_under_fault(pid)
    assert path.read_bytes() == torn
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == 0


def test_missing_dirty_journal_path_clears_and_recreates(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "recreated-event")
    path = leave_dirty_journal(disk, monkeypatch, 0)
    path.unlink()

    writer._flush_journal_buffer(pid)
    assert pid not in writer._DIRTY_JOURNAL_OFFSET
    assert_journal(disk)
    assert_spool(disk, "recreated-event")


def test_fresh_process_repairs_ondisk_torn_journal_tail(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "discover-fresh-journal")
    writer._flush_journal_buffer(pid)
    path = disk.paths["journal"]

    # Model what survives a process restart: only the seven torn bytes, no repair hint or pin.
    path.write_bytes(b'{"op":"')
    clear_disk_state()
    assert path.stat().st_size == 7
    assert not writer._DIRTY_JOURNAL_OFFSET
    assert not writer._DIRTY_IDENTITY
    assert not writer._DIRTY_PINNED_FD
    queue_journal_event(monkeypatch, "fresh-batch")
    writer._flush_journal_buffer(pid)

    _, _, fresh = records(disk.paths["spool"])
    assert_pairs(records(path), [fresh])


def test_repair_does_not_truncate_valid_records_appended_after_recovery(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "after-external-recovery")
    path = leave_dirty_journal(disk, monkeypatch, 0)
    pinned = os.fstat(writer._DIRTY_PINNED_FD[("journal", pid)])
    recovered = b'{"event":"recovered by another writer"}\n'
    with path.open("r+b") as journal:
        journal.write(recovered)
        journal.flush()
        os.fsync(journal.fileno())
    assert os.path.samestat(path.stat(), pinned)
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == 0

    writer._flush_journal_buffer(pid)
    assert_journal(disk, prefix=recovered)
    assert pid not in writer._DIRTY_JOURNAL_OFFSET


def test_rollback_boundary_underrun_fails_closed(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "existing-event")
    writer._flush_journal_buffer(pid)
    assert_journal(disk)
    original = disk.paths["journal"].read_bytes()
    boundary = len(original)
    queue_journal_event(monkeypatch, "pending-event")
    path = leave_dirty_journal(disk, monkeypatch, boundary)

    # Preserve the pinned inode; only its size falls behind the rollback boundary.
    with path.open("r+b") as journal:
        journal.truncate(boundary - 1)
    writes = []

    def track_write(fd, data):
        if is_journal_fd(disk, fd):
            writes.append(len(data))
        return disk.observe_write(fd, data)

    with monkeypatch.context() as retry:
        retry.setattr(writer.os, "write", track_write)
        flush_under_fault(pid)

    assert not writes, "Retry wrote behind an underrun rollback boundary"
    assert path.read_bytes() == original[:-1]
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == boundary


def seed_distinct_header(disk, monkeypatch):
    """Learn the real header wire format and change only its UUID, preserving its length."""
    queue_journal_event(monkeypatch, "seed-header")
    writer._flush_journal_buffer(os.getpid())
    assert_journal(disk)
    old = records(disk.paths["journal"])[0]["spool_uuid"]
    new = old[:-1] + ("0" if old[-1] != "0" else "1")
    assert disk.header.count(old.encode("ascii")) == 1
    return disk.header.replace(old.encode("ascii"), new.encode("ascii")), new


def test_header_cache_invalidated_on_inplace_rewrite(disk, monkeypatch):
    replacement, uuid = seed_distinct_header(disk, monkeypatch)
    assert writer._SPOOL_HEADER_CACHE
    path = disk.paths["spool"]
    before = path.stat()
    with path.open("r+b") as spool:
        spool.write(replacement)
    assert os.path.samestat(path.stat(), before)
    assert path.stat().st_size == before.st_size

    queue_journal_event(monkeypatch, "rewritten-header")
    writer._flush_journal_buffer(os.getpid())
    header, first, second = records(path)
    assert header == json.loads(replacement)
    journal = records(disk.paths["journal"])
    assert_pairs(journal, [first, second])
    assert journal[2]["spool_uuid"] == uuid


def test_header_toctou_never_returns_unwritten_phantom_header(disk, monkeypatch):
    competing, uuid = seed_distinct_header(disk, monkeypatch)
    path = disk.paths["spool"]
    clear_disk_state()
    writer._SPOOL_HEADER_CACHE.clear()
    path.unlink()

    real_open = os.open
    raced = []

    def race_open(file, flags, *args, **kwargs):
        if not raced and flags & (os.O_WRONLY | os.O_RDWR) and Path(os.fsdecode(file)) == path:
            assert not path.exists() or path.stat().st_size == 0
            path.write_bytes(competing)
            raced.append(path)
        return real_open(file, flags, *args, **kwargs)

    with monkeypatch.context() as racing:
        racing.setattr(writer.os, "open", race_open)
        succeeded = append("racing-header")
    assert raced == [path]
    if not succeeded:
        # Refusing the raced attempt is safe; a clean retry must use the winner's header.
        assert append("racing-header")

    writer._flush_journal_buffer(os.getpid())
    header, event = records(path)
    assert header == json.loads(competing)
    journal = records(disk.paths["journal"])[2:]
    assert_pairs(journal, [event])
    assert journal[0]["spool_uuid"] == uuid


def test_header_close_error_after_write_still_commits(disk, monkeypatch):
    close = os.close
    header_fds = set()
    failed = []

    def track_header_write(fd, data):
        if not disk.flushing and disk.header is None:
            header_fds.add(fd)
        return disk.observe_write(fd, data)

    def fail_header_close(fd):
        close(fd)
        if fd in header_fds:
            header_fds.remove(fd)
            assert disk.paths["spool"].read_bytes() == disk.header
            failed.append(fd)
            raise OSError(errno.EIO, "close failed after header write")

    with monkeypatch.context() as broken:
        broken.setattr(writer.os, "write", track_header_write)
        broken.setattr(writer.os, "close", fail_header_close)
        assert append("committed-header-close-error")

    assert len(failed) == 1
    writer._flush_journal_buffer(os.getpid())
    assert_spool(disk, "committed-header-close-error")
    assert_journal(disk)


def test_spool_append_close_error_after_fsync_still_commits(disk, monkeypatch):
    pid = os.getpid()
    fsync, close = os.fsync, os.close
    synced = set()
    failed = []

    def track_sync(fd):
        fsync(fd)
        path = disk.paths.get("spool")
        st = os.fstat(fd)
        if path is not None and os.path.samestat(st, path.stat()) and st.st_size > len(disk.header):
            synced.add(fd)

    def fail_synced_close(fd):
        close(fd)
        if fd in synced:
            synced.remove(fd)
            failed.append(fd)
            raise OSError(errno.EIO, "spool close failed after fsync")

    with monkeypatch.context() as broken:
        broken.setattr(writer.os, "fsync", track_sync)
        broken.setattr(writer.os, "close", fail_synced_close)
        assert append("committed-close-error")

    assert failed, "Expected a close failure after a successful spool body fsync"
    writer._flush_journal_buffer(pid)
    assert_spool(disk, "committed-close-error")
    assert_journal(disk)


@pytest.mark.parametrize("stage", ["header", "body", "dirty-body", "journal"])
def test_baseexception_rollback_and_spool_body_dirty_repair(disk, monkeypatch, stage):
    pid = os.getpid()
    if stage == "journal":
        queue_journal_event(monkeypatch, "interrupted-journal")
        disk.inject("journal", interrupt=True)
        with pytest.raises(KeyboardInterrupt, match="interrupted partial write"):
            writer._flush_journal_buffer(pid)
        assert disk.accepted == [7]
        path = disk.paths["journal"]
        assert not path.exists() or path.read_bytes() == b""
        writer._flush_journal_buffer(pid)
        assert_journal(disk)
        return

    def reject_body_rollback(fd, offset):
        assert os.path.samestat(os.fstat(fd), disk.paths["spool"].stat())
        assert offset == len(disk.header)
        raise OSError(errno.EIO, "body rollback failed")

    disk.inject("spool", interrupt=True, skip=int(stage != "header"))
    with monkeypatch.context() as broken:
        if stage == "dirty-body":
            broken.setattr(writer.os, "ftruncate", reject_body_rollback)
        with pytest.raises(KeyboardInterrupt, match="interrupted partial write"):
            append("interrupted-spool")

    assert disk.accepted == [7]
    path = disk.paths["spool"]
    if stage == "header":
        assert not path.exists() or path.read_bytes() == b""
        assert not writer._SPOOL_HEADER_CACHE
        disk.header = None
    elif stage == "body":
        assert path.read_bytes() == disk.header
    else:
        assert path.read_bytes().startswith(disk.header)
        assert path.stat().st_size == len(disk.header) + 7
        assert writer._DIRTY_SPOOL_OFFSET[pid] == len(disk.header)

    assert append("clean-spool-retry")
    assert_spool(disk, "clean-spool-retry")
    assert pid not in writer._DIRTY_SPOOL_OFFSET


def test_three_event_batch_correlation_and_reentrant_flush(disk, monkeypatch):
    pid = os.getpid()
    markers = ["first-in-batch", "second-in-batch", "third-in-batch"]
    for marker in markers:
        queue_journal_event(monkeypatch, marker)

    reentered = []
    inside = False

    def reenter_on_write(fd, data):
        nonlocal inside
        assert not inside, "Reentrant journal flush attempted another write"
        if disk.flushing and not reentered:
            reentered.append(fd)
            inside = True
            try:
                assert writer._IN_JOURNAL_FLUSH or impl._IN_JOURNAL_FLUSH
                writer._flush_journal_buffer(pid)
            finally:
                inside = False
        return disk.observe_write(fd, data)

    with monkeypatch.context() as nested:
        nested.setattr(writer.os, "write", reenter_on_write)
        writer._flush_journal_buffer(pid)

    assert len(reentered) == 1
    _, *events = records(disk.paths["spool"])
    assert len(events) == len(markers)
    for marker, event in zip(markers, events):
        assert json.dumps(marker) in json.dumps(event)
    path = disk.paths["journal"]
    assert_pairs(records(path), events)
    committed = path.read_bytes()
    writer._flush_journal_buffer(pid)
    assert path.read_bytes() == committed


def test_dirty_survivors_preserves_synced_drained_for_failed_record(tmp_path):
    path = tmp_path / 'journal.jsonl'
    begin = b'{"op":"begin","record_id":"shared"}\n'
    commit = b'{"op":"commit","record_id":"shared"}\n'
    drained = b'{"op":"drained","record_id":"shared"}\n'
    path.write_bytes(begin)
    with path.open('ab') as journal:
        journal.write(drained)
        journal.flush()
        os.fsync(journal.fileno())

    with path.open('rb') as journal:
        fd = journal.fileno()
        survivors = list(impl._dirty_survivors(fd, 0, os.fstat(fd).st_size, begin + commit))
    assert survivors == [(len(begin), drained)]


@pytest.mark.parametrize('layout', ['boundary', 'mixed', 'mixed-rotated'])
def test_unacknowledged_complete_envelope_not_replayed_twice(disk, monkeypatch, layout):
    pid = os.getpid()
    queue_journal_event(monkeypatch, 'failed-at-lf')
    batch = list(writer._JOURNAL_BUFFER[pid])
    assert len(batch) == 2

    def stop_after_begin(fd, data):
        if bytes(data) == b''.join(batch):
            return disk.observe_write(fd, batch[0])
        if is_journal_fd(disk, fd):
            raise OSError(errno.ENOSPC, 'stalled at envelope boundary')
        return disk.observe_write(fd, data)

    def block_rollback(fd, length):
        assert is_journal_fd(disk, fd) and length == 0
        raise OSError(errno.EIO, 'could not roll back complete envelope')

    with monkeypatch.context() as broken:
        broken.setattr(os, 'write', stop_after_begin)
        broken.setattr(os, 'ftruncate', block_rollback)
        flush_under_fault(pid)
    path = disk.paths['journal']
    assert path.read_bytes() == batch[0]
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == 0

    foreign = b'{"record_id":"other-writer","seq":1}\n'
    replacement = b'{"replacement":true}\n'
    if layout != 'boundary':
        with path.open('ab') as f:
            f.write(foreign)
            f.flush()
            os.fsync(f.fileno())
            f.write(b'{"torn":')
    if layout == 'mixed-rotated':
        rotated = path.with_suffix('.rotated')
        path.rename(rotated)
        path.write_bytes(replacement)

    writer._flush_journal_buffer(pid)
    if layout == 'mixed-rotated':
        assert rotated.read_bytes() == foreign
        assert_journal(disk, prefix=replacement)
    else:
        assert_journal(disk, prefix=foreign if layout == 'mixed' else b'')
    assert pid not in writer._DIRTY_JOURNAL_OFFSET
    assert ('journal', pid) not in impl._DIRTY_PAYLOAD


@pytest.mark.parametrize('rotate', [False, True])
def test_dirty_repair_preserves_synced_lines_before_torn_suffix(disk, monkeypatch, rotate):
    pid = os.getpid()
    queue_journal_event(monkeypatch, 'pending-replay')
    path = leave_dirty_journal(disk, monkeypatch, 0)
    original = path.with_suffix('.old') if rotate else path
    if rotate:
        path.rename(original)
        path.write_bytes(b'')
    foreign = b'{"record_id":"external-1"}\n{"record_id":"external-2"}\n'
    with original.open('wb') as f:
        f.write(foreign)
        f.flush()
        os.fsync(f.fileno())
        f.write(b'{"partial"')
    writer._flush_journal_buffer(pid)
    if rotate:
        assert original.read_bytes() == foreign
    assert_journal(disk, prefix=b'' if rotate else foreign)


def test_transient_header_inspection_error_does_not_quarantine(disk, monkeypatch):
    assert append('healthy')
    path = disk.paths['spool']
    st, raw = path.stat(), path.read_bytes()
    writer._SPOOL_HEADER_CACHE.clear()
    real_open = Path.open
    faults = []

    def fail_inspection(self, mode='r', *args, **kwargs):
        if self == path and mode == 'rb' and not faults:
            faults.append(self)
            raise OSError(errno.EIO, 'transient header inspection error')
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(Path, 'open', fail_inspection)
        assert not append('must-not-quarantine')
    assert faults == [path]
    assert os.path.samestat(st, path.stat())
    assert path.read_bytes() == raw
    assert append('retry-healthy')
    assert path.read_bytes().startswith(raw)


def test_keyboard_interrupt_releases_flush_guard(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, 'retry-interrupted-flush')
    disk.inject('journal', interrupt=True)
    with pytest.raises(KeyboardInterrupt):
        writer._flush_journal_buffer(pid)
    assert pid not in impl._IN_JOURNAL_FLUSH
    writer._flush_journal_buffer(pid)
    assert_journal(disk)


def test_failed_append_clears_previous_success(disk):
    assert append('committed')
    path = disk.paths['spool']
    raw = path.read_bytes()
    writer.spool_append({'not_json': object()})
    assert writer._LAST_APPEND_SUCCEEDED is False
    assert path.read_bytes() == raw
    assert append('committed-again')
    disk.inject('spool', stall=True)
    assert not append('short-write')
    assert writer._LAST_APPEND_SUCCEEDED is False


def test_repair_without_os_pread(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, 'seek-fallback')
    path = leave_dirty_journal(disk, monkeypatch, 0)
    monkeypatch.delattr(os, 'pread', raising=False)
    with path.open('rb', buffering=0) as f:
        f.seek(5)
        assert impl._pread_compat(f.fileno(), 3, 1) == path.read_bytes()[1:4]
        assert f.tell() == 5
    writer._flush_journal_buffer(pid)
    assert_journal(disk)

    committed = path.read_bytes()
    with path.open('ab') as f:
        f.write(b'{"torn":')
    queue_journal_event(monkeypatch, 'fresh-tail-fallback')
    writer._flush_journal_buffer(pid)
    assert path.read_bytes().startswith(committed)
    assert_pairs(records(path), records(disk.paths['spool'])[1:])
