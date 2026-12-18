"""entity_export — ONE entity-wide export pipeline, python port.

The route-level contract mirrors streamEntityExport: response headers, file
naming, template selection and meta-derived ExportConfig. Export rows come
from service.stream(query), the same filter surface as list.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

from .export_engine import export_data_with_template_to_stream

NEVER_EXPORTED = {"version", "deleted_at", "created_by", "updated_by", "deleted_by"}


def iana_helper_fields(meta: dict[str, Any]) -> set[str]:
    out = set()
    for col in meta.get("columns") or []:
        toggle = col.get("datetime_iana_toggle") or {}
        field = toggle.get("record_iana_field")
        if field:
            out.add(field)
    return out


def default_export_columns(meta: dict[str, Any]) -> list[dict[str, Any]]:
    helpers = iana_helper_fields(meta)
    return sorted(
        [c for c in (meta.get("columns") or []) if c.get("key") not in NEVER_EXPORTED and c.get("key") not in helpers],
        key=lambda c: c.get("order", 0),
    )


def _numeric_scale(pg_type: str | None) -> int | None:
    """Scale extraction from the physical pg_type — numeric(p,s) carries the
    decimal scale as a fact of the column; every other form carries none."""
    if not pg_type:
        return None
    match = re.fullmatch(r"numeric\(\d+,(\d+)\)", pg_type)
    return int(match.group(1)) if match else None


def export_field_metadata(col: dict[str, Any]) -> dict[str, Any]:
    """Byte-mirror of the reference derivation — the meta knows, the export
    never asks (export-formatting-engine lane Fase 2, user-ratified forks):
    boolean/dateonly/currency/percentage/precision derive from type/uom/pg_type
    with zero dev declaration."""
    toggle = col.get("datetime_iana_toggle") or {}
    tz_field = toggle.get("record_iana_field")
    typ = col.get("type")
    uom = col.get("uom") or {}
    scale = _numeric_scale(col.get("pg_type"))
    precision = {"precision": scale} if scale is not None else {}
    if typ == "datetime":
        return {"type": "date", "timezoneField": tz_field} if tz_field else {"type": "datetime", "precision": "seconds"}
    if typ == "date":
        # A civil calendar date — never an instant, never zone-shifted in any
        # format. (Time-of-day — meta format:"time" — is deliberately NOT
        # derived here: zero real consumers exist and its persistence shape is
        # unproven; it will be designed on evidence when the first consumer
        # lands. Ratified scope exclusion, export-formatting-engine Fase 2 F3.)
        return {"type": "dateonly"}
    if typ == "boolean":
        return {"type": "boolean"}
    if typ == "number":
        if uom.get("kind") == "currency" and uom.get("field"):
            return {"type": "currency", "currencyField": uom["field"], **precision}
        if uom.get("kind") == "percent":
            return {"type": "percentage", **precision}
        return {"type": "number", **precision}
    return {"type": "string"}


def humanize(key: str) -> str:
    return re.sub(r"\b\w", lambda m: m.group(0).upper(), key.replace("_", " "))


def _export_timestamp() -> str:
    iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return iso.replace(":", "-").replace(".", "-")


def _content_type(file_type: str) -> str:
    if file_type == "xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if file_type == "html":
        return "text/html"
    return "text/csv"


async def stream_entity_export(opts: dict[str, Any], query: dict[str, Any], res: Any) -> None:
    entity_name = opts["entity_name"]
    meta = opts["meta"]
    stream = opts["stream"]
    cfg = opts.get("export") or {}
    file_type = query.get("file_type")
    locale = query.get("locale") or "en-GB"

    if cfg.get("columns"):
        wanted = list(cfg["columns"])
        cols = sorted(
            [c for c in (meta.get("columns") or []) if c.get("key") in wanted],
            key=lambda c: wanted.index(c["key"]),
        )
    else:
        cols = default_export_columns(meta)

    # --- dev pattern validation FIRST — before any response header: a
    # malformed dev pattern is a loud construction error that must surface
    # as a refusal, never as a 200 with a broken stream. Byte-mirror of the
    # reference ordering (Fase 3a).
    formats = cfg.get("formats") or {}
    format_fields = formats.get("fields") or {}
    for col in cols:
        dev_pattern = (format_fields.get(col["key"]) or {}).get("pattern")
        if dev_pattern is not None:
            # Two disjoint grammars (Fase 3b): the digit tokens 0/# classify
            # the numeric family; everything else routes datetime. Each family
            # carries its own construction-error surface — byte-mirror of the
            # reference dispatch, misuse is loud never silent.
            from .export_numeric import classify_export_pattern, parse_numeric_pattern, validate_numeric_for_column

            derived = export_field_metadata(col)
            if classify_export_pattern(dev_pattern) == "numeric":
                validate_numeric_for_column(
                    parse_numeric_pattern(dev_pattern, col["key"]),
                    derived.get("type"),
                    col["key"],
                )
            else:
                from .export_ldml import parse_ldml_pattern, validate_ldml_for_column

                validate_ldml_for_column(
                    parse_ldml_pattern(dev_pattern, col["key"]),
                    derived.get("type"),
                    derived.get("timezoneField") or derived.get("timezone_field"),
                    col["key"],
                )

    filename = f"{entity_name}-export-{_export_timestamp()}.{file_type}"
    # Python HttpResponse is buffered and explicit-status; write_head(200)
    # is the exact equivalent of the TS ServerResponse default 200 status.
    res.write_head(
        200,
        {
            "Content-Type": _content_type(str(file_type)),
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )

    resolver = cfg.get("dict_resolver") or cfg.get("dictResolver")
    try:
        resolved = await resolver(locale) if resolver else None
    except Exception:
        resolved = None
    dictionary = resolved or {}

    translations: dict[str, str] = {}
    field_mapping: dict[str, str] = {}
    fields: dict[str, dict[str, Any]] = {}
    for col in cols:
        key = col["key"]
        field_mapping[key] = key
        # Dev pattern override (Fase 3a): validated above — before the first
        # response byte — so a malformed pattern is a loud construction
        # error, never a mid-stream failure. The overlay wins over meta
        # derivation in every consumption layer.
        dev_pattern = (format_fields.get(key) or {}).get("pattern")
        if dev_pattern is not None:
            fields[key] = {**export_field_metadata(col), "pattern": dev_pattern}
        else:
            fields[key] = export_field_metadata(col)
        translations[f"col_{key}"] = dictionary.get(col.get("label_key")) or humanize(key)

    def cap(value: str) -> str:
        return value[:1].upper() + value[1:]

    ens = meta.get("entities_ns") or "system"
    entity_labels = cfg.get("entity_labels") or cfg.get("entityLabels") or {
        "singular": cap(dictionary.get(f"{ens}.entities.{entity_name}.singular") or humanize(entity_name)),
        "plural": cap(dictionary.get(f"{ens}.entities.{entity_name}.plural") or f"{humanize(entity_name)}s"),
    }

    config = {
        "locale": locale,
        "default_timezone": query.get("timezone") or "Europe/Rome",
        "entity": entity_labels,
        "translations": translations,
        "field_mapping": field_mapping,
        "metadata": {"fields": fields},
        "data": stream(query),
    }

    templates = cfg.get("templates") or {}
    if file_type == "html":
        template_path = templates.get("html") or os.path.join(os.getcwd(), "templates", f"{entity_name}_export_template.html")
    else:
        template_path = templates.get("xlsx") or os.path.join(os.getcwd(), "templates", f"{entity_name}_export_template.xlsx")

    await export_data_with_template_to_stream(str(template_path), res, str(file_type), config)
