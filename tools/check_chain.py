"""check_chain.py — the enforcement chain runner, mirror of the TS
`test = check:standards && vitest` doctrine: gates BEFORE tests, in order.

    python tools/check_chain.py            (from the repo root)

Order: check-standards → check-types → unittest. The first failing gate
stops the chain — a violation is never hidden behind a green test run.
"""
import subprocess
import sys
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

ROOT = Path(__file__).resolve().parent.parent

STEPS = [
    ("check-standards", [sys.executable, "tools/check_standards.py", "src"]),
    ("check-types", [sys.executable, "tools/check_types.py", "src/primebrick_sdk"]),
    ("unittest", [sys.executable, "-m", "unittest", "discover", "tests"]),
]

import os
env = dict(os.environ)
env["PYTHONPATH"] = "src"

for name, cmd in STEPS:
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    tail = (proc.stdout.strip().splitlines() or [""])[-1]
    err_tail = (proc.stderr.strip().splitlines() or [""])[-1]
    if proc.returncode != 0:
        print(f"CHAIN RED at {name}:")
        print("\n".join((proc.stdout + proc.stderr).strip().splitlines()[-15:]))
        sys.exit(1)
    print(f"  ✓ {name}: {tail if tail else err_tail}")
print("CHAIN GREEN — standards + types + tests")
sys.exit(0)
