import copy
import errno
import json
import os
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".claude/hooks"))
try:
    import _lib.spool_writer as writer
finally:
    sys.path.pop(0)


class Disk:
    """Observe real files; short writes change both the return value and the file."""

    def __init__(self, root):
        self.root = root
        self.write = os.write
        self.flushing = False
        self.fault = None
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
            if not self.accepted:
                assert len(data) > 7
                count = self.write(fd, data[:7])
                self.accepted.append(count)
                return count
            if self.stall:
                self.accepted.append(0)
                return 0
        return self.write(fd, data)

    def inject(self, stream, *, stall):
        self.accepted.clear()
        self.fault = stream
        self.stall = stall


def clear_disk_state():
    repair = getattr(writer, "_rollback_repair", None)
    loaded_repair = sys.modules.get(f"{writer.__package__}._rollback_repair")
    fds = set()
    for module in (writer, repair, loaded_repair):
        for name in ("_SPOOL_HEADER_FD", "_DIRTY_PINNED_FD"):
            table = getattr(module, name, None)
            if table is not None:
                fds.update(fd for fd in table.values() if isinstance(fd, int) and fd >= 0)
                table.clear()
        for name in ("_DIRTY_IDENTITY", "_DIRTY_SPOOL_OFFSET", "_DIRTY_JOURNAL_OFFSET"):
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
        observed.flushing = True
        try:
            return flush(pid)
        finally:
            observed.flushing = False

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


def records(path):
    """Require complete JSONL framing, counting neither blank nor torn lines as valid."""
    raw = path.read_bytes()
    if not raw:
        return []
    assert raw.endswith(b"\n"), f"Incomplete record in {path.name}"
    rows = [json.loads(line) for line in raw[:-1].split(b"\n")]
    assert all(isinstance(row, dict) for row in rows)
    return rows


def assert_spool(disk, marker):
    path = disk.paths["spool"]
    with path.open("rb") as reopened:
        assert reopened.readline() == disk.header
    header, event = records(path)
    assert header == json.loads(disk.header)
    assert header
    assert json.dumps(marker) in json.dumps(event)


def assert_journal(disk):
    journal = records(disk.paths["journal"])
    operations = [row.get("op", row.get("operation")) for row in journal]
    assert operations == ["begin", "commit"]
    begin, commit = journal
    assert isinstance(begin["record_id"], str) and begin["record_id"].strip()
    assert begin["record_id"] == commit["record_id"]
    assert begin["spool_uuid"] == commit["spool_uuid"]
    assert begin["ordinal_within_file"] == commit["ordinal_within_file"]
    assert begin["sha256_of_line"] == commit["sha256_of_line"]
    if "spool" in disk.paths:
        _, event = records(disk.paths["spool"])
        assert event["record_id"] == begin["record_id"]


def test_control_normal_disk(disk):
    assert append("control-event")
    writer._flush_journal_buffer(os.getpid())
    assert_spool(disk, "control-event")
    assert_journal(disk)


def test_header_short_write_completes_valid_spool(disk):
    disk.inject("spool", stall=False)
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

    # No new append: the original pending pair must survive every failed flush.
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
    queue_journal_event(monkeypatch, "discover-journal")
    writer._flush_journal_buffer(pid)
    queue_journal_event(monkeypatch, "pending-on-replacement")

    path = disk.paths["journal"]
    replacement = path.with_name("replacement.tmp")
    original = b"replacement journal bytes\n"
    replacement.write_bytes(original)
    replacement.replace(path)

    repair = getattr(writer, "_rollback_repair", None)
    loaded_repair = sys.modules.get(f"{writer.__package__}._rollback_repair")
    identities = [
        module._DIRTY_IDENTITY for module in (writer, repair, loaded_repair)
        if hasattr(module, "_DIRTY_IDENTITY")
    ]
    assert identities, "Expected a journal rollback identity map"
    for table in identities:
        monkeypatch.setitem(table, ("journal", pid), (0, 0))
    writer._DIRTY_JOURNAL_OFFSET[pid] = 0

    flush_under_fault(pid)
    assert path.read_bytes() == original, "Unknown identity must not authorize truncation or append"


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
    assert writer._DIRTY_JOURNAL_OFFSET[pid] == boundary
    path = disk.paths["journal"]
    assert path.stat().st_size == boundary + 7
    return path


def test_unpinned_os_dup_failure_refuses_truncation(disk, monkeypatch):
    pid = os.getpid()
    queue_journal_event(monkeypatch, "unpinned-event")
    path = leave_dirty_journal(disk, monkeypatch, 0, fail_dup=True)
    replacement = path.with_name("fresh.tmp")
    untouched = b"replacement must survive an unpinned retry\n"
    replacement.write_bytes(untouched)
    replacement.replace(path)

    truncate = os.ftruncate
    attempts = []

    def track_truncate(fd, length):
        if is_journal_fd(disk, fd):
            attempts.append(length)
        return truncate(fd, length)

    with monkeypatch.context() as retry:
        retry.setattr(writer.os, "ftruncate", track_truncate)
        flush_under_fault(pid)

    assert not attempts, "An unpinned rollback must not truncate the replacement"
    assert path.read_bytes() == untouched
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


def test_spool_append_close_error_after_fsync_still_commits(disk, monkeypatch):
    pid = os.getpid()
    fsync, close = os.fsync, os.close
    synced = set()
    failed = []

    def track_sync(fd):
        fsync(fd)
        path = disk.paths.get("spool")
        if path is not None and os.path.samestat(os.fstat(fd), path.stat()):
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

    assert failed, "Expected a close failure after a successful spool fsync"
    writer._flush_journal_buffer(pid)
    assert_spool(disk, "committed-close-error")
    assert_journal(disk)