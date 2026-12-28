"""check_types.py — mypy gate with a known-violations baseline ledger.

Mirror of the TS check-standards known-violations doctrine: a type error
that exists today is ledgered with its full identity (file+line+message);
the gate FAILS on any NEW error and on any baseline entry that no longer
exists (the ledger is shrinking-only — entries never silently rot).

Usage: python tools/check_types.py src/primebrick_sdk [--update-baseline]
Exit 0 = no new type errors. The baseline file lives at the repo root:
`type-baseline.json` — never hand-edit except to remove entries.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "type-baseline.json"
ERROR_RE = re.compile(r"^(.+?):(\d+): error: (.+?)  \[([a-z0-9\-]+)\]\s*$")


def run_mypy(target: str) -> list[dict]:
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", target, "--ignore-missing-imports",
         "--no-error-summary", "--show-error-codes", "--no-color-output"],
        capture_output=True, text=True, cwd=ROOT,
    )
    errors = []
    for line in (proc.stdout or "").splitlines():
        m = ERROR_RE.match(line.strip())
        if m:
            errors.append({
                "file": m.group(1).replace("\\", "/"),
                "line": int(m.group(2)),
                "message": m.group(3),
                "code": m.group(4),
            })
    return errors


def identity(e: dict) -> str:
    return f"{e['file']}:{e['message']}[{e['code']}]"


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("usage: python tools/check_types.py <target> [--update-baseline]", file=sys.stderr)
        return 2
    target = args[0]
    errors = run_mypy(target)

    if "--update-baseline" in args:
        entries = sorted({identity(e) for e in errors})
        BASELINE.write_text(json.dumps({"violations": entries}, indent=2) + "\n", encoding="utf-8")
        print(f"baseline rewritten: {len(entries)} entries — review the diff before committing")
        return 0

    baseline: set[str] = set()
    if BASELINE.exists():
        baseline = set((json.loads(BASELINE.read_text(encoding="utf-8")).get("violations") or []))

    current = {identity(e): e for e in errors}
    new_errors = [e for ident, e in current.items() if ident not in baseline]
    stale = [ident for ident in baseline if ident not in current]

    failures = []
    for e in new_errors:
        failures.append(f"NEW type error: {e['file']}:{e['line']}: {e['message']} [{e['code']}]")
    for ident in stale:
        failures.append(f"baseline entry no longer reproduces (fixed? remove it — the ledger is shrinking-only): {ident}")

    if failures:
        print(f"CHECK-TYPES RED — {len(failures)} violation(s):")
        for f in failures:
            print(f"  ✗ {f}")
        return 1
    print(f"CHECK-TYPES GREEN — {len(errors)} ledgered baseline error(s), no new violations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
