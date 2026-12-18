"""export_numeric — dev numeric pattern override (Fase 3b, B.8 + F8 ratified).

Byte-mirror of the reference `src/export/numeric-pattern.ts`. The closed ICU
decimal subset: `0` digit-always, `#` digit-optional, `.` decimal point, `,`
grouping, `%` percent (x100 in the decimal domain), `;` optional negative
subpattern, `'...'` LDML quoting, `¤`/`¤¤` currency symbol/ISO-code resolved
PER-ROW from the row's own currency data (valid only on currency-meta
columns). Everything else — `E` scientific, `@` significant digits, `*`
padding, any letter — is a loud construction error.

Culture semantics (F8 ratified):
  naked pattern   → culture-INVARIANT in csv/xlsx (data surfaces),
                    request culture in html (the human surface IS culture)
  `:{raw}`        → invariant in EVERY surface — the explicit ETL pin
  `:{<bcp47>}`    → the declared culture in every surface, validated against
                    the measured set — unmeasured is a loud error

Rounding is half-up in the DECIMAL domain (shortest-round-trip digits),
owned by this module in both languages — never delegated to library luck:
binary FP would round 7.5 down (0.075 is inexact in binary), the decimal
domain renders 8 — the fiscal truth the user expects.
"""

from __future__ import annotations

import re
from typing import Any

from .export_helpers import canonical_js_number
from .rpc_router import Error

# ---------------------------------------------------------------------------
# culture tables — probe-derived from Intl (2026-12-18), closed measured set,
# byte-mirror of the reference tables. invariant: en-shaped separators,
# currency always the ISO code (the machine form — the invariant culture is
# the ETL surface, not a human locale).
# ---------------------------------------------------------------------------

NUMERIC_CULTURES: dict[str, dict[str, Any]] = {
    "invariant": {"decimal": ".", "grouping": ",", "currency": {}},
    "en-GB": {"decimal": ".", "grouping": ",", "currency": {"EUR": "€", "USD": "US$", "GBP": "£", "JPY": "JP¥"}},
    "it-IT": {"decimal": ",", "grouping": ".", "currency": {"EUR": "€", "GBP": "£"}},
}

RAW_CULTURE_KEYWORD = "raw"

# NBSP — it-IT currency spacing carries U+00A0 by ICU measurement; the escape
# is the byte-exact construction doctrine (transport layers eat literals).
NBSP = " "


def measured_culture_tags() -> list[str]:
    return [k for k in NUMERIC_CULTURES if k != "invariant"]


def _culture_of(key: str) -> dict[str, Any]:
    return NUMERIC_CULTURES.get(key) or NUMERIC_CULTURES["invariant"]


def _err(column_key: str, why: str) -> Error:
    return Error(f'export pattern for column "{column_key}": {why}')


# ---------------------------------------------------------------------------
# pattern structure
# ---------------------------------------------------------------------------

def _empty_subpattern() -> dict[str, Any]:
    return {
        "prefix": [],
        "suffix": [],
        "grouping": False,
        "minFrac": 0,
        "maxFrac": 0,
        "percent": False,
        "regionText": "",
    }


def _parse_subpattern(text: str, column_key: str) -> dict[str, Any]:
    """Quote-aware scan of one subpattern: digit region vs affixes, currency
    and percent tokens. LDML quoting identical to datetime: '...' literal,
    '' apostrophe escape inside and outside quotes."""
    chars: list[dict[str, Any]] = []
    i = 0
    in_quote = False
    while i < len(text):
        ch = text[i]
        if in_quote:
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    chars.append({"ch": "'", "digit": False})
                    i += 2
                    continue
                in_quote = False
                i += 1
                continue
            chars.append({"ch": ch, "digit": False})
            i += 1
            continue
        if ch == "'":
            if i + 1 < len(text) and text[i + 1] == "'":
                chars.append({"ch": "'", "digit": False})
                i += 2
                continue
            in_quote = True
            i += 1
            continue
        chars.append({"ch": ch, "digit": ch in ("0", "#")})
        i += 1
    if in_quote:
        raise _err(column_key, f'unterminated quoted literal in numeric pattern "{text}" — the closing apostrophe is mandatory')

    digit_positions = [idx for idx, c in enumerate(chars) if c["digit"]]
    if not digit_positions:
        raise _err(column_key, f'numeric pattern "{text}" carries no digit tokens at all — 0 and # are the digit grammar')
    first_digit = digit_positions[0]
    last_digit = digit_positions[-1]
    region_start = first_digit
    region_end = last_digit

    prefix_chars = chars[:region_start]
    region_chars = chars[region_start:region_end + 1]
    suffix_chars = chars[region_end + 1:]

    percent = False
    saw_currency = False

    def build_affix(part_chars: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal percent, saw_currency
        parts: list[dict[str, Any]] = []
        buf = ""

        def flush() -> None:
            nonlocal buf
            if buf:
                parts.append({"kind": "lit", "text": buf})
                buf = ""

        k = 0
        while k < len(part_chars):
            ch = part_chars[k]["ch"]
            if ch == "%":
                if percent:
                    raise _err(column_key, f'percent token appears twice in numeric pattern "{text}" — one percent per subpattern')
                percent = True
                buf += "%"
                k += 1
                continue
            if ch == "¤":
                flush()
                doubled = k + 1 < len(part_chars) and part_chars[k + 1]["ch"] == "¤"
                if saw_currency:
                    raise _err(column_key, f'currency token appears twice in numeric pattern "{text}" — one currency position per subpattern')
                saw_currency = True
                parts.append({"kind": "currency", "form": "code" if doubled else "symbol"})
                if doubled:
                    k += 1
                k += 1
                continue
            buf += ch
            k += 1
        flush()
        return parts

    prefix = build_affix(prefix_chars)
    suffix = build_affix(suffix_chars)

    region_text = "".join(c["ch"] for c in region_chars)
    if region_text.count(".") > 1:
        raise _err(column_key, f'numeric pattern "{text}" carries more than one decimal point — malformed digit region')
    if region_text.endswith(".") or region_text.endswith(","):
        raise _err(column_key, f'numeric pattern "{text}" ends with a dangling separator — malformed digit region')
    split = region_text.split(".")
    int_part = split[0]
    frac_part = split[1] if len(split) > 1 else ""
    if frac_part and not re.fullmatch(r"[0#]+", frac_part):
        raise _err(column_key, f'numeric pattern "{text}": grouping separators after the decimal point are malformed')
    if not re.fullmatch(r"[0#]([0#,]*[0#])?", int_part) and not re.fullmatch(r"[0#]", int_part):
        raise _err(column_key, f'numeric pattern "{text}": malformed integer digit region "{int_part}"')
    grouping = "," in int_part
    zeros_frac = frac_part.count("0")
    hashes_frac = frac_part.count("#")
    if zeros_frac > 0 and hashes_frac > 0 and frac_part.index("#") < frac_part.rindex("0"):
        raise _err(column_key, f'numeric pattern "{text}": mandatory digits after optional ones in the fraction — 0# order is fixed')

    return {
        "prefix": prefix,
        "suffix": suffix,
        "grouping": grouping,
        "minFrac": zeros_frac,
        "maxFrac": zeros_frac + hashes_frac,
        "percent": percent,
        "regionText": region_text,
    }


def parse_numeric_pattern(pattern: str, column_key: str) -> dict[str, Any]:
    body = pattern
    culture: dict[str, Any] = {"kind": "naked"}
    suffix_match = re.match(r"^(.*):\{([^}]*)\}\s*$", pattern)
    if suffix_match:
        body = suffix_match.group(1)
        content = suffix_match.group(2)
        if content == RAW_CULTURE_KEYWORD:
            culture = {"kind": "raw"}
        elif re.fullmatch(r"[a-zA-Z]{2,3}(-[a-zA-Z0-9]+)*", content):
            if content not in measured_culture_tags():
                raise _err(
                    column_key,
                    f'culture "{content}" is outside the measured culture set [{", ".join(measured_culture_tags())}, raw] — '
                    "adding a culture means measuring the reference and extending the tables, never a silent fallback",
                )
            culture = {"kind": "declared", "tag": content}
        else:
            raise _err(
                column_key,
                f'"{content}" is not a valid culture declaration — the numeric suffix grammar is :{{raw}} or :{{<bcp47>}} (zones are meaningless on numbers)',
            )

    # typo-guard: quote-aware scan for letters OUTSIDE quoted literals.
    in_q = False
    k = 0
    while k < len(body):
        ch = body[k]
        if in_q:
            if ch == "'":
                if k + 1 < len(body) and body[k + 1] == "'":
                    k += 2
                    continue
                in_q = False
            k += 1
            continue
        if ch == "'":
            if k + 1 < len(body) and body[k + 1] == "'":
                k += 2
                continue
            in_q = True
            k += 1
            continue
        if ch.isalpha() and ch.isascii():
            if ch.lower() == "e":
                raise _err(
                    column_key,
                    f'scientific notation is outside the closed numeric subset — "E" in "{body}" is a construction error, never silent',
                )
            raise _err(
                column_key,
                f'unknown token letter "{ch}" in numeric pattern "{body}" — the supported subset is 0 # . , % ¤ ; with quoted literals',
            )
        k += 1

    sections = body.split(";")
    if len(sections) > 2:
        raise _err(column_key, f'numeric pattern "{body}" carries more than one negative-section separator ";" — malformed')
    positive = _parse_subpattern(sections[0], column_key)
    negative = _parse_subpattern(sections[1], column_key) if len(sections) == 2 else None
    has_currency = any(
        p.get("kind") == "currency"
        for p in positive["prefix"] + positive["suffix"] + ((negative["prefix"] + negative["suffix"]) if negative else [])
    )
    return {"positive": positive, "negative": negative, "culture": culture, "hasCurrency": has_currency}


_numeric_parse_cache: dict[str, dict[str, Any]] = {}


def cached_parse_numeric(pattern: str, column_key: str) -> dict[str, Any]:
    hit = _numeric_parse_cache.get(pattern)
    if hit is not None:
        return hit
    parsed = parse_numeric_pattern(pattern, column_key)
    _numeric_parse_cache[pattern] = parsed
    return parsed


# ---------------------------------------------------------------------------
# validation — the construction-error surface
# ---------------------------------------------------------------------------

NUMERIC_TYPES = {"number", "currency", "percentage"}


def validate_numeric_for_column(parsed: dict[str, Any], export_type: str, column_key: str) -> None:
    if export_type not in NUMERIC_TYPES:
        raise _err(
            column_key,
            f'numeric pattern on type "{export_type}" — the pattern family must match the column type family (numeric patterns apply to number/currency/percentage)',
        )
    if parsed["hasCurrency"] and export_type != "currency":
        raise _err(
            column_key,
            "the currency token ¤ requires currency meta — this column carries no per-row currency data to resolve (never silent)",
        )


# ---------------------------------------------------------------------------
# rendering — decimal-domain arithmetic, half-up rounding, culture fill
# ---------------------------------------------------------------------------

def _decimal_digits(value: float) -> tuple[str, str]:
    """Shortest-round-trip decimal digits of a finite positive number — the
    ECMAScript digit sequence via canonical_js_number, exponential notation
    expanded away. Returns (int_digits, frac_digits)."""
    s = canonical_js_number(value)
    if "e" in s or "E" in s:
        m = re.match(r"^(\d)(?:\.(\d+))?[eE]([+-]?\d+)$", s)
        if m:
            int_part = m.group(1)
            frac_part = m.group(2) or ""
            exp = int(m.group(3))
            digits = int_part + frac_part
            point = 1 + exp
            if point <= 0:
                s = "0." + "0" * (-point) + digits
            elif point >= len(digits):
                s = digits + "0" * (point - len(digits))
            else:
                s = digits[:point] + "." + digits[point:]
    dot = s.find(".")
    if dot == -1:
        return s, ""
    return s[:dot], s[dot + 1:]


def _round_half_up(int_digits: str, frac_digits: str, max_frac: int) -> tuple[str, str]:
    """half-up rounding in the decimal-digit domain — a first-dropped digit
    >= 5 rounds up with carry propagation into the integer digits. Half-up,
    not half-even, by design (fiscal truth)."""
    int_d = re.sub(r"^0+(?=\d)", "", int_digits)
    frac_d = frac_digits
    if len(frac_d) <= max_frac:
        return int_d, frac_d.ljust(max_frac, "0")
    kept = frac_d[:max_frac]
    first_dropped = ord(frac_d[max_frac]) - 48
    carry = 1 if first_dropped >= 5 else 0
    kept_digits = [] if len(kept) == 0 else [ord(c) - 48 for c in kept]
    int_arr = [ord(c) - 48 for c in int_d]
    pos = len(kept_digits) - 1
    while carry > 0 and pos >= 0:
        total = kept_digits[pos] + carry
        kept_digits[pos] = total % 10
        carry = total // 10
        pos -= 1
    pos = len(int_arr) - 1
    while carry > 0 and pos >= 0:
        total = int_arr[pos] + carry
        int_arr[pos] = total % 10
        carry = total // 10
        pos -= 1
    if carry > 0:
        int_arr.insert(0, carry)
    frac_out = "" if max_frac == 0 else "".join(str(d) for d in kept_digits).ljust(max_frac, "0")
    return "".join(str(d) for d in int_arr), frac_out


def _shift_two_right(int_digits: str, frac_digits: str) -> tuple[str, str]:
    """decimal-point shift for percent: multiply by 100 in the digit domain —
    never in binary FP, where 0.075*100 is not exactly 7.5."""
    all_digits = int_digits + frac_digits
    point_pos = len(int_digits) + 2
    if point_pos >= len(all_digits):
        return all_digits.ljust(point_pos, "0"), ""
    return all_digits[:point_pos], all_digits[point_pos:]


def _group_int(int_digits: str, sep: str) -> str:
    out: list[str] = []
    count = 0
    for i in range(len(int_digits) - 1, -1, -1):
        out.insert(0, int_digits[i])
        count += 1
        if count % 3 == 0 and i > 0:
            out.insert(0, sep)
    return "".join(out)


def _render_affix(parts: list[dict[str, Any]], culture: dict[str, Any], currency_code: str | None) -> str:
    out = ""
    for p in parts:
        if p["kind"] == "lit":
            out += p["text"]
        else:
            code = currency_code or ""
            out += code if p["form"] == "code" else culture["currency"].get(code, code)
    return out


def _render_digits(sub: dict[str, Any], abs_value: float, culture: dict[str, Any]) -> str:
    int_d, frac_d = _decimal_digits(abs_value)
    if sub["percent"]:
        int_d, frac_d = _shift_two_right(int_d, frac_d)
    int_d, frac_d = _round_half_up(int_d, frac_d, sub["maxFrac"])
    # strip optional-fraction trailing zeros down to the mandatory width —
    # '#' is digit-if-significant, never a zero-padding token.
    while len(frac_d) > sub["minFrac"] and frac_d.endswith("0"):
        frac_d = frac_d[:-1]
    if len(frac_d) < sub["minFrac"]:
        frac_d = frac_d.ljust(sub["minFrac"], "0")
    # ICU/Excel behavior: optional-only fractions drop the separator when the
    # fraction is empty — the clean-render rule (the Excel trailing-separator
    # artifact is explicitly NOT reproduced here).
    int_out = _group_int(int_d, culture["grouping"]) if sub["grouping"] else int_d
    return int_out + culture["decimal"] + frac_d if len(frac_d) > 0 else int_out


def render_numeric_value(parsed: dict[str, Any], value: float, ctx: dict[str, Any]) -> str:
    culture = _culture_of(ctx["cultureKey"])
    negative = value < 0
    abs_value = abs(value)
    sub = parsed["negative"] if (negative and parsed["negative"]) else parsed["positive"]
    digits = _render_digits(sub, abs_value, culture)
    currency_code = ctx.get("currencyCode")
    body = _render_affix(sub["prefix"], culture, currency_code) + digits + _render_affix(sub["suffix"], culture, currency_code)
    if negative and not parsed["negative"]:
        pos = parsed["positive"]
        return "-" + _render_affix(pos["prefix"], culture, currency_code) + digits + _render_affix(pos["suffix"], culture, currency_code)
    return body


# ---------------------------------------------------------------------------
# xlsx numFmt conversion — mechanical; the file is culture-neutral by
# construction (probe-proven: separators follow the reader's machine always).
# Currency literals resolve per-row at conversion time.
# ---------------------------------------------------------------------------

def _excel_affix(parts: list[dict[str, Any]], culture: dict[str, Any], currency_code: str | None) -> str:
    out = ""
    for p in parts:
        if p["kind"] == "lit":
            if re.fullmatch(r"[\s/.:\-%]+", p["text"]):
                out += p["text"]
            else:
                out += '"' + p["text"].replace('"', '""') + '"'
        else:
            code = currency_code or ""
            symbol = code if p["form"] == "code" else culture["currency"].get(code, code)
            out += '"' + symbol.replace('"', '""') + '"'
    return out


def numeric_to_excel_numfmt(parsed: dict[str, Any], culture_key: str, currency_code: str | None) -> str:
    culture = _culture_of(culture_key)
    pos = parsed["positive"]
    positive = (
        _excel_affix(pos["prefix"], culture, currency_code)
        + pos["regionText"]
        + _excel_affix(pos["suffix"], culture, currency_code)
    )
    if not parsed["negative"]:
        return positive
    neg = parsed["negative"]
    negative = (
        _excel_affix(neg["prefix"], culture, currency_code)
        + neg["regionText"]
        + _excel_affix(neg["suffix"], culture, currency_code)
    )
    return f"{positive};{negative}"


# ---------------------------------------------------------------------------
# culture resolution — F8 ratified matrix: naked follows the surface nature,
# the suffix pins explicitly. raw = invariant everywhere.
# ---------------------------------------------------------------------------

def resolve_numeric_culture_key(parsed: dict[str, Any], surface: str, request_locale: str) -> str:
    if parsed["culture"]["kind"] == "raw":
        return "invariant"
    if parsed["culture"]["kind"] == "declared":
        return parsed["culture"]["tag"]
    # naked: data surfaces render invariant; the human surface IS culture.
    return request_locale if surface == "html" else "invariant"


# ---------------------------------------------------------------------------
# family classification — the two grammars are disjoint by construction:
# numeric digit tokens 0/# decide; everything else routes datetime so the
# Fase-3a error surface stays byte-exact.
# ---------------------------------------------------------------------------

def classify_export_pattern(pattern: str) -> str:
    body = re.sub(r":\{[^}]*\}\s*$", "", pattern)
    in_q = False
    k = 0
    while k < len(body):
        ch = body[k]
        if in_q:
            if ch == "'":
                if k + 1 < len(body) and body[k + 1] == "'":
                    k += 2
                    continue
                in_q = False
            k += 1
            continue
        if ch == "'":
            if k + 1 < len(body) and body[k + 1] == "'":
                k += 2
                continue
            in_q = True
            k += 1
            continue
        if ch in ("0", "#"):
            return "numeric"
        k += 1
    return "datetime"
