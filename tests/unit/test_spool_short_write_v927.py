"""SPOOL-01: sync complete JSONL writes, never a stalled partial write."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".claude" / "hooks"))
import _lib.spool_writer as writer


@pytest.fixture
def spool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(writer, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(writer, "_errors_path", lambda: tmp_path / "audit-log.errors")
    monkeypatch.setattr(writer, "_JOURNAL_BUFFER", {})
    monkeypatch.setattr(writer, "_LAST_APPEND_SUCCEEDED", False)
    return tmp_path


class _WriteProbe:
    def __init__(
        self, patch: pytest.MonkeyPatch, spool: Path, stall: bool, first_record: dict[str, str]
    ) -> None:
        real_write = writer.os.write
        real_sync = writer._sync_appended_data
        self.calls = 0
        self.sync_entries: list[int] = []
        self.snapshots: list[tuple[Path, bytes]] = []

        target: os.stat_result | None = None
        self.body_start = 0
        self.first_line = b""

        def short_write(fd: int, data: bytes) -> int:
            nonlocal target
            if target is None:
                line = bytes(data).partition(b"\n")[0]
                try:
                    entry = json.loads(line)
                except ValueError:
                    return real_write(fd, data)
                if not isinstance(entry, dict) or not first_record.items() <= entry.items():
                    return real_write(fd, data)
                # Retry buffers are suffixes, so identify subsequent writes by file, not payload.
                target = os.fstat(fd)
                self.body_start = target.st_size
                self.first_line = line + b"\n"
            elif not os.path.samestat(os.fstat(fd), target):
                return real_write(fd, data)
            self.calls += 1
            if stall and self.calls == 2:
                return 0
            if stall and self.calls > 2:
                pytest.fail("writer continued after a zero-byte write")
            return real_write(fd, memoryview(data)[:7])

        def observe_sync(fd: int, *args: Any, **kwargs: Any) -> Any:
            if target is None or not os.path.samestat(os.fstat(fd), target):
                return real_sync(fd, *args, **kwargs)
            self.sync_entries.append(self.calls)
            (path,) = (p for p in spool.rglob("*") if os.path.samestat(p.stat(), target))
            self.snapshots.append((path, path.read_bytes()))
            return real_sync(fd, *args, **kwargs)

        patch.setattr(writer.os, "write", short_write)
        patch.setattr(writer, "_sync_appended_data", observe_sync)

    def completed(self, expected: bytes | None = None) -> None:
        assert self.calls > 1
        assert self.sync_entries == [self.calls], "sync must follow the final write"
        ((path, at_sync),) = self.snapshots
        assert path.read_bytes() == at_sync
        body = at_sync[self.body_start:]
        assert body == (self.first_line if expected is None else expected)

    def stalled(self) -> None:
        assert self.calls == 2
        assert self.sync_entries == []


@pytest.mark.parametrize("stall", [False, True], ids=["partial", "zero-on-second"])
def test_spool_append(spool: Path, monkeypatch: pytest.MonkeyPatch, stall: bool) -> None:
    record = {"message": "an append requiring several seven-byte writes"}
    # Start with the opposite status so a stale result cannot satisfy the test.
    monkeypatch.setattr(writer, "_LAST_APPEND_SUCCEEDED", stall)
    probe = _WriteProbe(monkeypatch, spool, stall, record)

    writer.spool_append(record)

    if stall:
        probe.stalled()
        assert writer._LAST_APPEND_SUCCEEDED is False
    else:
        probe.completed()
        assert writer._LAST_APPEND_SUCCEEDED is True


@pytest.mark.parametrize("stall", [False, True], ids=["partial", "zero-on-second"])
def test_flush_journal_buffer(spool: Path, monkeypatch: pytest.MonkeyPatch, stall: bool) -> None:
    pid = os.getpid()
    records = [{"message": "first buffered record"}, {"message": "distinct final buffered record"}]
    lines = [(json.dumps(record) + "\n").encode("utf-8") for record in records]
    # Keep an independent expectation to detect in-place loss of buffered lines.
    writer._JOURNAL_BUFFER[pid] = lines.copy()
    probe = _WriteProbe(monkeypatch, spool, stall, records[0])

    writer._flush_journal_buffer(pid)

    if stall:
        probe.stalled()
        assert writer._JOURNAL_BUFFER[pid] == lines
    else:
        probe.completed(b"".join(lines))
