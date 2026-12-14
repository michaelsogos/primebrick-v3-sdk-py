"""check_standards.py — python mirror of primebrick-v3-sdk/tools/check-standards.ts.

Enforcement-over-verification: doctrinal rules are grep-enforced on the
source BEFORE tests run — a skippable check is not enforcement. One shared
tool for the whole python ecosystem (core-py / dal-py / sdk-py / bricks):
each repo activates and scopes rules through `.devin/check-standards.json`.

Zero dependencies — stdlib only. Usage:

    python tools/check_standards.py src [--root <repo-root>]

Exit 0 = conforming; exit 1 = violations printed as
`file:line: [rule-id] hint`.

Exemptions (same doctrine as the TS mirror):

    line:  ... # standards-exempt: <rule-id>[,<rule-id>...] — <reason required>
    file:  # standards-exempt-file: <rule-id>[,<rule-id>...] — <reason required>

An exemption without a reason is itself a violation (`exempt-form`).
"""
import json
import re
import sys
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

# ─── rule table — python-adapted mirror of the TS doctrinal set ─────────────
# Each rule: id, pattern, hint. Rules scan line-by-line over .py sources.

RULES: list[dict] = [
    {
        "id": "ext-json",
        "pattern": re.compile(r"\bjson\.(?:dumps|loads|dump|load)\s*\("),
        "hint": "wire payloads never pass through native json — use the primebrick_core ext-json codec (bigint-safe canonical wire)",
    },
    {
        "id": "pg-driver",
        "pattern": re.compile(r"(?:^|\s)(?:import\s+psycopg\b|from\s+psycopg\b)"),
        "hint": "driver access only via primebrick-dal-py — consumers never import psycopg directly",
    },
    {
        "id": "raw-query",
        "pattern": re.compile(r"\.execute\s*\("),
        "hint": "raw SQL execution — consumers go through the dal-py executor/repository doors, never cursor.execute directly",
    },
    {
        "id": "dal-gateway",
        "pattern": re.compile(r"\b(?:init_dal|get_dal|reset_dal)\s*\("),
        "hint": "data access via the owning service/dal door — init_dal/get_dal/reset_dal only inside the declared allowlist",
    },
    {
        "id": "no-print",
        "pattern": re.compile(r"(?<![\w.])print\s*\("),
        "hint": "raw print — route diagnostics through the logger: print bypasses levels, formatting, trace correlation and transport",
    },
    {
        "id": "event-bus-ownership",
        "pattern": re.compile(r"(?:subscribe\w*|filter_subject)\s*[:(]?\s*[\"']events\."),
        "hint": "entity-domain events are consumed ONLY by job-handler — cross-service reactions are job_triggers rows, never direct subscriptions",
    },
    {
        "id": "ephemeral-publish",
        "pattern": re.compile(r"\bnc\.publish\s*\("),
        "hint": "fire-and-forget publish — silent message loss if the consumer is down; use the JetStream-durable door or justify the ephemeral exception inline",
    },
    {
        "id": "error-detail-serialize",
        "pattern": re.compile(r"(?:detail|message|error_detail)\s*[:=]\s*[^\n]*\bjson\.dumps"),
        "hint": "never serialize into error detail/message — detail is human text; structured payloads travel as native objects",
    },
]

EXEMPT_RE = re.compile(r"#\s*standards-exempt:\s*([a-z0-9\-,\s]+?)\s*(—|--)\s*(\S.*)$")
EXEMPT_FORMLESS_RE = re.compile(r"#\s*standards-exempt:\s*([a-z0-9\-,\s]+)\s*$")
EXEMPT_FILE_RE = re.compile(r"#\s*standards-exempt-file:\s*([a-z0-9\-,\s]+?)\s*(—|--)\s*(\S.*)$")
EXEMPT_FILE_FORMLESS_RE = re.compile(r"#\s*standards-exempt-file:\s*([a-z0-9\-,\s]+)\s*$")


def load_config(root: Path) -> dict:
    cfg_path = root / ".devin" / "check-standards.json"
    if cfg_path.exists():
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    return {}


def rule_config(config: dict, rule_id: str) -> dict:
    return (config.get("rules") or {}).get(rule_id) or {}


def scan_file(path: Path, rel: str, active: list[dict], config: dict, violations: list[str]) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()

    # file-level exemptions live in the header region — the module docstring
    # plus the leading comment block, up to the first real code line. Docstring
    # length varies per module; a fixed line window would miss legitimate headers.
    file_exempts: set[str] = set()
    header: list[str] = []
    in_docstring = False
    docstring_done = False
    for line in lines:
        stripped = line.strip()
        if not docstring_done:
            if not in_docstring and stripped.startswith('"""'):
                if stripped.count('"""') == 1:
                    in_docstring = True
                header.append(line)
                continue
            if in_docstring:
                header.append(line)
                if '"""' in stripped:
                    in_docstring = False
                    docstring_done = True
                continue
            docstring_done = True
        if stripped == "" or stripped.startswith("#"):
            header.append(line)
            continue
        if stripped.startswith(("import ", "from ")) and not file_exempts:
            header.append(line)
            continue
        break
    for line in header:
        m = EXEMPT_FILE_RE.search(line)
        if m:
            for rid in m.group(1).split(","):
                file_exempts.add(rid.strip())
        elif EXEMPT_FILE_FORMLESS_RE.search(line):
            violations.append(f"{rel}:1: [exempt-form] standards-exempt-file without a reason — '# standards-exempt-file: <id> — <reason>'")
            break

    for lineno, line in enumerate(lines, 1):
        line_exempts: set[str] = set()
        m = EXEMPT_RE.search(line)
        if m:
            for rid in m.group(1).split(","):
                line_exempts.add(rid.strip())
        elif EXEMPT_FORMLESS_RE.search(line):
            violations.append(f"{rel}:{lineno}: [exempt-form] standards-exempt without a reason — '# standards-exempt: <id> — <reason>'")
            continue

        for rule in active:
            rid = rule["id"]
            if rid in file_exempts or rid in line_exempts:
                continue
            rcfg = rule_config(config, rid)
            allow = rcfg.get("allowPaths") or []
            if any(rel == a or rel.startswith(a.rstrip("/") + "/") for a in allow):
                continue
            applies = rcfg.get("appliesTo") or []
            if applies and not any(rel.startswith(aa.rstrip("/") + "/") or rel == aa for aa in applies):
                continue
            if rule["pattern"].search(line):
                violations.append(f"{rel}:{lineno}: [{rid}] {rule['hint']}")


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("usage: python tools/check_standards.py <srcDir> [--root <repo-root>]", file=sys.stderr)
        return 2
    src_dir = Path(args[0])
    root = Path.cwd()
    if "--root" in args:
        root = Path(args[args.index("--root") + 1])
    if not src_dir.is_dir():
        print(f"check-standards: source directory not found: {src_dir}", file=sys.stderr)
        return 2

    config = load_config(root)
    active: list[dict] = []
    for rule in RULES:
        rcfg = rule_config(config, rule["id"])
        if rcfg.get("enabled") is False:
            continue
        active.append(rule)

    violations: list[str] = []
    files = sorted(src_dir.rglob("*.py"))
    for path in files:
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(src_dir).as_posix()
        scan_file(path, rel, active, config, violations)

    if violations:
        print(f"CHECK-STANDARDS RED — {len(violations)} violation(s):")
        for v in violations:
            print(f"  ✗ {v}")
        return 1
    print(f"CHECK-STANDARDS GREEN — {len(files)} files, {len(active)} active rules")
    return 0


if __name__ == "__main__":
    sys.exit(main())
