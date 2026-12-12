from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from orch.ledger import UsageLedger

# Each writer appends long lines, so unlocked writes would have a real chance to interleave.
WRITER = """
import sys
from pathlib import Path
from orch.ledger import UsageLedger
ledger = UsageLedger(Path(sys.argv[1]))
for i in range(50):
    ledger.append("work", {"writer": sys.argv[2], "i": i, "pad": "x" * 20000})
"""


def test_one_file_per_account(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "usage")
    ledger.append("a", {"n": 1})
    ledger.append("b", {"n": 2})
    ledger.append("a", {"n": 3})
    lines = ledger.path("a").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["n"] for line in lines] == [1, 3]
    assert b"\r\n" not in ledger.path("a").read_bytes()


def test_parallel_processes_do_not_interleave(tmp_path: Path) -> None:
    writers = [
        subprocess.Popen([sys.executable, "-c", WRITER, str(tmp_path), str(n)]) for n in range(4)
    ]
    assert [w.wait(timeout=60) for w in writers] == [0, 0, 0, 0]
    lines = UsageLedger(tmp_path).path("work").read_text(encoding="utf-8").splitlines()
    entries = [json.loads(line) for line in lines]
    assert len(entries) == 200
    assert {(e["writer"], e["i"]) for e in entries} == {
        (str(n), i) for n in range(4) for i in range(50)
    }
