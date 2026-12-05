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
    dirty_offsets = (writer._DIRTY_SPOOL_OFFSET, writer._DIRTY_JOURNAL_OFFSET)
    try:
        for offsets in dirty_offsets:
            offsets.clear()
        yield observed
    finally:
        for offsets in dirty_offsets:
            offsets.clear()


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