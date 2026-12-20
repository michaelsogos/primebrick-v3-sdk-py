"""logger — python mirror of primebrick-v3-sdk/src/lifecycle/logger.ts.

Host structured logger, byte-comparable to the TS reference (measured
contract, fabric-spec logger-format surface): fixed-width columns, ANSI
colors honoring NO_COLOR/FORCE_COLOR, level filtering, stderr routing for
warn/error, tags in amber, inspect-compatible multiline meta.
"""
import os
import re
import sys
from datetime import datetime, timezone

ESC = chr(27)


def _color_enabled() -> bool:
    env = os.environ
    if env.get("FORCE_COLOR") == "1":
        return True
    if "NO_COLOR" in env:
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


COLOR_ENABLED = _color_enabled()

C = {
    "reset": f"{ESC}[0m",
    "dim": f"{ESC}[2m",
    "gray": f"{ESC}[90m",
    "green": f"{ESC}[32m",
    "blue": f"{ESC}[94m",
    "magenta": f"{ESC}[95m",
    "magenta_dark": f"{ESC}[35m",
    "cyan": f"{ESC}[36m",
    "yellow": f"{ESC}[33m",
    "amber": f"{ESC}[38;5;214m",
    "red": f"{ESC}[31m",
    # inspect value colors reset to default-fg (39), exactly like util.inspect
    "str_open": f"{ESC}[32m",
    "num_open": f"{ESC}[33m",
    "val_close": f"{ESC}[39m",
}

LEVEL_COLOR = {
    "debug": C["gray"],
    "info": C["cyan"],
    "done": C["green"],
    "warn": C["yellow"],
    "error": C["red"],
}

LEVEL_ORDER = {"debug": 10, "info": 20, "done": 25, "warn": 30, "error": 40}

TAG_COLUMN_WIDTH = 26


def _detect_package_identity() -> dict:
    """Derive service identity from the nearest package artifact, walking up
    from the entry file — python mirror of the TS detectPackageIdentity
    doctrine. pyproject.toml is the pythonic artifact and wins at the same
    level; package.json is honored as fallback for hybrid fixture trees.
    Derived once at import — the tag never flips mid-boot."""
    import sys as _sys
    from pathlib import Path

    entry = Path(_sys.argv[0]).resolve().parent if _sys.argv and _sys.argv[0] else Path.cwd()
    current = entry
    for _ in range(8):
        pyproject = current / "pyproject.toml"
        if pyproject.exists():
            try:
                import tomllib

                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
                proj = data.get("project", {})
                if proj.get("name"):
                    return {"service": str(proj["name"]), "version": str(proj.get("version")) if proj.get("version") else None}
            except Exception:
                pass
        pkg = current / "package.json"
        if pkg.exists():
            try:
                import json as _json  # standards-exempt: ext-json — local package.json identity read, never wire traffic; the codec dependency would be circular here

                data = _json.loads(pkg.read_text(encoding="utf-8"))
                if data.get("name"):
                    return {"service": str(data["name"]), "version": str(data["version"]) if data.get("version") else None}
            except Exception:
                pass
        if current.parent == current:
            break
        current = current.parent
    return {"service": "app", "version": None}


_DETECTED = _detect_package_identity()

_state: dict[str, "str | None"] = {
    "level": "info",
    "format": "pretty",
    "service": _DETECTED["service"],
    "version": _DETECTED["version"],
}


def set_log_options(opts: dict) -> None:
    if opts.get("level"):
        _state["level"] = opts["level"]
    if opts.get("format"):
        _state["format"] = opts["format"]
    if opts.get("service"):
        _state["service"] = opts["service"]
    if "version" in opts:
        _state["version"] = opts["version"]


def _paint(code: str, s: str) -> str:
    return f"{code}{s}{C['reset']}" if COLOR_ENABLED else s


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ─── inspect-compatible formatter (byte-mirror of node util.inspect) ────────

_IDENT_RE_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")


def _is_identifier(key: str) -> bool:
    if not key or key[0].isdigit():
        return False
    return all(ch in _IDENT_RE_CHARS for ch in key)


def _js_string(value: str) -> str:
    """Single-quoted JS literal; backslash-escapes internal quotes/backslashes.
    Control bytes never reach the stream raw — same escaping as the TS sdk
    deterministic formatter (logger.ts inspectStringLiteral), the two are one
    contract in two languages."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    escaped = re.sub(
        "[\x00-\x08\x0b\x0c\x0e-\x1f]",
        lambda m: "\\u" + format(ord(m.group(0)), "04x"),
        escaped,
    )
    return f"'{escaped}'"


def _js_number(value) -> str:
    if isinstance(value, bool):
        raise TypeError("bool is not number")
    if isinstance(value, int):
        return str(value)
    if value == int(value):
        return str(int(value))
    return repr(value)


def _styled(text: str, open_code: str) -> str:
    if not COLOR_ENABLED:
        return text
    return f"{open_code}{text}{C['val_close']}"


def _inspect_scalar(value) -> str:
    if isinstance(value, bool):
        return _styled("true" if value else "false", C["num_open"])
    if value is None:
        return _styled("null", C["num_open"])
    if isinstance(value, str):
        return _styled(_js_string(value), C["str_open"])
    if isinstance(value, (int, float)):
        return _styled(_js_number(value), C["num_open"])
    return _styled(_js_string(str(value)), C["str_open"])


def _inspect(value, indent: int) -> str:
    """Multiline inspect: one entry per line, indent+2 per depth — the
    compact:false depth:null rendering of node util.inspect."""
    pad = " " * indent
    child_pad = " " * (indent + 2)
    if isinstance(value, dict):
        if not value:
            return "{}"
        items = []
        for k, v in value.items():
            key = k if _is_identifier(str(k)) else _js_string(str(k))
            items.append(f"{child_pad}{key}: {_inspect(v, indent + 2)}")
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        items = [f"{child_pad}{_inspect(v, indent + 2)}" for v in value]
        return "[\n" + ",\n".join(items) + "\n" + pad + "]"
    return _inspect_scalar(value)


def format_line(level: str, msg: str, meta: dict | None = None) -> str:
    ts = _iso_now()
    tags = []
    if meta and isinstance(meta.get("tags"), list):
        tags = [t for t in meta["tags"] if isinstance(t, str)]

    trace_part = ""  # no OTel span surface in python yet — v1 contract measures the no-span case
    meta_part = ""
    meta_body = {k: v for k, v in (meta or {}).items() if k != "tags"}
    if meta_body:
        stack = meta_body.get("stack") if isinstance(meta_body.get("stack"), str) else None
        body = {k: v for k, v in meta_body.items() if k != "stack"} if stack is not None else meta_body
        if body:
            meta_part += "\n" + "\n".join("  " + line for line in _inspect(body, 0).split("\n"))
        if stack is not None:
            meta_part += "\n" + _paint(C["gray"], "\n".join("  " + line for line in stack.split("\n")))

    service = _state["service"]
    version = _state.get("version")
    raw_tag = f"[{service}{('#' + version) if version else ''}]"
    tag = (
        _paint(C["magenta"], f"[{service}")
        + (_paint(C["magenta_dark"], f"#{version}") if version else "")
        + _paint(C["magenta"], "]")
        + " " * max(0, TAG_COLUMN_WIDTH - len(raw_tag))
    )
    tags_part = ""
    if tags:
        tags_part = " " + " ".join(_paint(C["amber"], f"[{t}]") for t in tags)
    return f"{_paint(C['blue'], ts)} {_paint(LEVEL_COLOR[level], level.ljust(5))}{trace_part} {tag}{tags_part} {msg}{meta_part}\n"


def _emit(level: str, msg: str, meta: dict | None = None) -> None:
    if LEVEL_ORDER[level] < LEVEL_ORDER[str(_state["level"])]:
        return
    line = format_line(level, msg, meta)
    sink = sys.stderr if level in ("error", "warn") else sys.stdout
    sink.write(line)
    sink.flush()


class _Logger:
    def debug(self, msg: str, meta: dict | None = None) -> None:
        _emit("debug", msg, meta)

    def info(self, msg: str, meta: dict | None = None) -> None:
        _emit("info", msg, meta)

    def done(self, msg: str, meta: dict | None = None) -> None:
        _emit("done", msg, meta)

    def warn(self, msg: str, meta: dict | None = None) -> None:
        _emit("warn", msg, meta)

    def error(self, msg: str, meta: dict | None = None) -> None:
        _emit("error", msg, meta)


logger = _Logger()
