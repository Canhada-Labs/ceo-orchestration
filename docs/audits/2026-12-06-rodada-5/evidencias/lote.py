"""Local disk reliability controls. Run with the repository as the argument."""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

arg = argparse.ArgumentParser()
arg.add_argument("repo", type=Path)
args = arg.parse_args()
sys.path.insert(0, str(args.repo.resolve() / ".claude/hooks"))
import _lib.spool_writer as writer


def read_records(file):
    valid = []
    invalid = 0
    for line in file.read_bytes().splitlines() if file.exists() else []:
        try:
            valid.append(json.loads(line))
        except ValueError:
            invalid += 1
    return valid, invalid


def probe(directory, scenario):
    pid = os.getpid()
    write = os.write
    shortened = False
    stall = False
    def disk_write(fd, data):
        nonlocal shortened, stall
        data = bytes(data)
        if scenario == "header" and not shortened and b'"_spool_header":true' in data:
            shortened = True
            return write(fd, data[:7])
        journal = writer._journal_path(pid)
        if scenario == "journal" and journal.exists() and os.path.samestat(os.fstat(fd), journal.stat()):
            if not shortened:
                shortened = True
                return write(fd, data[:7])
            if not stall:
                stall = True
                return 0
        return write(fd, data)
    with patch.object(writer, "_state_dir", return_value=directory), patch.object(writer, "_errors_path", return_value=directory / "errors"), patch.object(writer, "_JOURNAL_BUFFER", {}), patch.object(writer, "_SPOOL_HEADER_CACHE", {}), patch.object(writer, "_ORDINAL_COUNTER", {}):
        with patch.object(os, "write", side_effect=disk_write):
            for message in ("lote A","lote B","lote C"):
                writer.spool_append({"message": message})
            writer._flush_journal_buffer(pid)
        writer._flush_journal_buffer(pid)
        spool, spool_invalid = read_records(writer._spool_path(pid))
        journal, journal_invalid = read_records(writer._journal_path(pid))
        return {"acknowledged": writer._LAST_APPEND_SUCCEEDED, "valid_header": bool(spool and spool[0].get("_spool_header")), "invalid_spool_records":spool_invalid,"invalid_journal_records":journal_invalid,"ids_do_journal":[row.get("record_id") for row in journal], "ids_do_spool":[row.get("record_id") for row in spool if row.get("message")], "journal_operations":[row.get("op") for row in journal], "partial_write_applied": shortened, "stall_applied": stall}

results = {}
for name in ("control","header","journal"):
    with tempfile.TemporaryDirectory() as work:
        results[name] = probe(Path(work), name)
print(json.dumps(results, indent=2))
