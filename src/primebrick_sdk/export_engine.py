"""export_engine — python port of the template-based export renderer.

openpyxl is the ratified xlsx adapter (W16c user decision). The observable
contract is the HTTP/user-facing workbook semantics, not openpyxl internals:
this module deliberately mirrors the reference renderer's row/table behavior,
including the fact that data-row template number formats are not preserved in
the stream path while ExcelJS assigns mm-dd-yy to Date cells.
"""

from __future__ import annotations

import re
from datetime import datetime
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.worksheet.filters import AutoFilter
from openpyxl.worksheet.table import Table, TableColumn, TableStyleInfo

import csv as _csv_module

from .export_helpers import (
    apply_timezone,
    canonical_js_number,
    convert_to_csv_row,
    display_decimal_cap,
    currency_decimal_width,
    format_html_currency,
    format_html_date,
    format_html_number,
    format_html_percentage,
    get_excel_currency_pattern,
    get_excel_date_pattern,
    get_excel_datetime_pattern,
    get_excel_number_pattern,
    get_excel_percentage_pattern,
    parse_civil_date,
    serialize_csv_value,
)

BUNDLED_I18N: dict[str, dict[str, str]] = {
    "en-GB": {
        "Customer": "Customer",
        "Customers": "Customers",
        "report_title": "Customer Report",
        "col_id": "ID",
        "col_name": "Name",
        "col_email": "Email",
        "col_created_at": "Created At",
        "col_price": "Price",
        "col_status": "Status",
    },
    "it-IT": {
        "Customer": "Cliente",
        "Customers": "Clienti",
        "report_title": "Report Clienti",
        "col_id": "ID",
        "col_name": "Nome",
        "col_email": "Email",
        "col_created_at": "Creato il",
        "col_price": "Prezzo",
        "col_status": "Stato",
    },
}


def resolve_field_name(field_name: str, field_mapping: dict[str, str]) -> str:
    return field_mapping.get(field_name) or field_name


def resolve_translation(translation_key: str, field_mapping: dict[str, str], translations: dict[str, str]) -> str:
    mapped = field_mapping.get(translation_key) or translation_key
    return translations.get(mapped) or translation_key


def load_translations(locale: str) -> dict[str, str]:
    return dict(BUNDLED_I18N.get(locale) or {})


async def _aiter_data(data: Any):
    if hasattr(data, "__aiter__"):
        async for row in data:
            yield row
    else:
        for row in data:
            yield row


def _scan_xlsx_template(template_path: str, field_mapping: dict[str, str], translations: dict[str, str]):
    workbook = load_workbook(template_path)
    sheet = workbook.worksheets[0] if workbook.worksheets else None
    if sheet is None:
        raise RuntimeError("Template must have at least one worksheet")
    data_start_row = -1
    static_rows: dict[int, dict[int, Any]] = {}
    col_mapping: dict[int, str] = {}
    max_col = sheet.max_column
    for row in sheet.iter_rows():
        is_data_row = False
        row_values: dict[int, Any] = {}
        for cell in row:
            raw = "" if cell.value is None else str(cell.value)
            if raw.startswith("{#"):
                is_data_row = True
                field_name = raw.replace("{#", "").replace("}", "")
                col_mapping[cell.column] = field_name
                row_values[cell.column] = ""
            elif raw.startswith("{?"):
                key = raw.replace("{?", "").replace("}", "")
                row_values[cell.column] = resolve_translation(key, field_mapping, translations)
            else:
                row_values[cell.column] = cell.value
        if is_data_row:
            data_start_row = row[0].row
        elif data_start_row == -1:
            static_rows[row[0].row] = row_values
    if data_start_row == -1:
        raise RuntimeError("Invalid template: no vertical loop tag {#field} found")
    return workbook, sheet, data_start_row, static_rows, col_mapping, max_col


def _values_from_sparse(row_values: dict[int, Any], max_col: int) -> list[Any]:
    return [row_values.get(c) for c in range(1, max_col + 1)]


def _prepare_typed_value(record: dict[str, Any], mapped: str, metadata: dict[str, Any], default_timezone: str) -> Any:
    value = record.get(mapped)
    field_metadata = (metadata.get("fields") or {}).get(mapped)
    if field_metadata and value is not None and value != "":
        typ = field_metadata.get("type")
        if typ in ("date", "datetime"):
            if field_metadata.get("pattern"):
                # Dev pattern wins (Fase 3a): the serial bakes the wall-clock
                # of the DECLARED zone resolution — never the ambient toggle.
                # Byte-mirror of the reference: components re-anchored as a
                # naive datetime (openpyxl rejects tz-aware), exactly the
                # parse_civil_date wall-anchor doctrine.
                from .export_ldml import cached_parse_ldml, resolve_wall_components

                wall = resolve_wall_components(
                    value,
                    cached_parse_ldml(field_metadata["pattern"], mapped),
                    record,
                    field_metadata.get("timezoneField") or field_metadata.get("timezone_field"),
                    default_timezone,
                )
                if wall:
                    return datetime(
                        wall["year"], wall["month"], wall["day"],
                        wall["hour"], wall["minute"], wall["second"],
                    )
                return value
            tz_key = field_metadata.get("timezoneField") or field_metadata.get("timezone_field")
            tz = record.get(tz_key) if tz_key else None
            return apply_timezone(value, tz, default_timezone)
        if typ == "dateonly":
            # Civil calendar date — face-value midnight-UTC; apply_timezone
            # NEVER runs: the day is the value, not an instant.
            return parse_civil_date(value)
    return value


async def export_csv(template_path: str, output_stream: Any, config: dict[str, Any]) -> None:
    """csv export — byte-mirror of the reference canonical contract
    (user-ratified design 2026-12-17): csv is a DATA surface. The dialect is
    owned by the stdlib csv writer (RFC 4180 minimal quoting, CRLF record
    terminators — stdlib quotes bare-LF fields exactly like the reference
    engine's additive quoted_match) with the UTF-8 BOM emitted once at stream
    start. Type serialization is upstream per-cell through serialize_csv_value
    over the RAW record: apply_timezone never runs in the csv path — the
    instant is the value, wall-clock conversion is xlsx/html rendering."""
    translations = {**load_translations(config["locale"]), **config.get("translations", {})}
    workbook, _sheet, data_start_row, static_rows, col_mapping, max_col = _scan_xlsx_template(
        template_path, config.get("field_mapping", {}), translations
    )
    workbook.close()

    output_stream.write("\ufeff")
    writer = _csv_module.writer(output_stream, lineterminator="\r\n", quoting=_csv_module.QUOTE_MINIMAL)

    for row_no in range(1, data_start_row):
        static_values = _values_from_sparse(static_rows.get(row_no, {}), max_col)
        writer.writerow([
            "" if v is None else (canonical_js_number(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v))
            for v in static_values
        ])

    fields_meta = (config.get("metadata", {}) or {}).get("fields") or {}
    default_timezone = config.get("default_timezone", "UTC")
    async for record in _aiter_data(config["data"]):
        # sparse-position construction mirroring the reference: holes in the
        # template column positions render as empty cells, never collapsing
        # the column alignment.
        sparse: dict[int, str] = {}
        for col_number in col_mapping:
            mapped = resolve_field_name(col_mapping[col_number], config.get("field_mapping", {}))
            meta = fields_meta.get(mapped) or {}
            # Dev pattern override context (Fase 3a) — byte-mirror of the
            # reference buildCsvDataRow hints: the RAW record flows in so
            # per-row zone resolution reads the row's own siblings.
            sparse[col_number] = serialize_csv_value(
                record.get(mapped),
                meta.get("type"),
                pattern=meta.get("pattern"),
                locale=config["locale"],
                record=record,
                timezone_field=meta.get("timezoneField") or meta.get("timezone_field"),
                currency_field=meta.get("currencyField") or meta.get("currency_field"),
                default_timezone=default_timezone,
            )
        row_data = [sparse.get(c, "") for c in range(1, max_col + 1)]
        writer.writerow(row_data)
    output_stream.end()


_HANDLEBARS_ESCAPE = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#x27;",
    "`": "&#x60;",
    "=": "&#x3D;",
}


def handlebars_escape(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    return "".join(_HANDLEBARS_ESCAPE.get(ch, ch) for ch in text)


def preprocess_template(template: str) -> str:
    processed = re.sub(r"(?<!\{)\{#([^}]+)\}(?!\})", r"{{\1}}", template)
    return re.sub(r"(?<!\{)\{\?([^}]+)\}(?!\})", r"{{\1}}", processed)


def render_handlebars_subset(template: str, context: dict[str, Any], data: list[dict[str, Any]]) -> str:
    """The measured Handlebars surface: {{#each data}} blocks plus escaped
    variable interpolation. Blocks are processed before root variables."""
    each_re = re.compile(r"\{\{#each data\}\}(.*?)\{\{/each\}\}", re.DOTALL)

    def render_block(block: str, row: dict[str, Any]) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1).strip()
            return handlebars_escape(row.get(key, context.get(key, "")))
        return re.sub(r"\{\{\s*([^#/{][^}]*)\s*\}\}", repl, block)

    def each_repl(match: re.Match[str]) -> str:
        return "".join(render_block(match.group(1), row) for row in data)

    # Handlebars standalone-line removal: a block marker occupying its own
    # line removes that line (and its newline) from the output.
    template = re.sub(r"^[ \t]*\{\{#each data\}\}[ \t]*(?:\r?\n)", "{{#each data}}", template, flags=re.MULTILINE)
    template = re.sub(r"^[ \t]*\{\{/each\}\}[ \t]*(?:\r?\n)", "{{/each}}", template, flags=re.MULTILINE)
    rendered = each_re.sub(each_repl, template)

    def root_repl(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        return handlebars_escape(context.get(key, ""))

    return re.sub(r"\{\{\s*([^#/{][^}]*)\s*\}\}", root_repl, rendered)


async def export_html(template_path: str, output_stream: Any, config: dict[str, Any]) -> None:
    translations = {**load_translations(config["locale"]), **config.get("translations", {})}
    template = Path(template_path).read_text(encoding="utf-8")
    processed = preprocess_template(template)
    records = []
    field_mapping = config.get("field_mapping", {})
    metadata = config.get("metadata", {})
    default_timezone = config.get("default_timezone", "Europe/Rome")
    async for record in _aiter_data(config["data"]):
        formatted: dict[str, Any] = {}
        for field_name, original in record.items():
            mapped = resolve_field_name(field_name, field_mapping)
            field_metadata = (metadata.get("fields") or {}).get(mapped)
            value = original
            if field_metadata:
                typ = field_metadata.get("type")
                tz_key = field_metadata.get("timezoneField") or field_metadata.get("timezone_field")
                tz = record.get(tz_key) if tz_key else None
                # Dev pattern override (Fase 3a) — wins over every default
                # rendering: byte-exact LDML output in the request culture,
                # zone conversion only where the pattern declares it.
                # Byte-mirror of the reference if/else structure: empty/null
                # values fall through to the type branches (they render "").
                if field_metadata.get("pattern") and value not in (None, ""):
                    from .export_numeric import (
                        cached_parse_numeric,
                        classify_export_pattern,
                        render_numeric_value,
                        resolve_numeric_culture_key,
                    )

                    if classify_export_pattern(field_metadata["pattern"]) == "numeric":
                        # Dev numeric pattern wins (Fase 3b) — html is the human
                        # surface: naked renders in the REQUEST culture, :{raw}
                        # pins invariant even here. ¤ resolves per-row from the
                        # row's own currency data. Byte-mirror of the reference.
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            parsed_num = cached_parse_numeric(field_metadata["pattern"], mapped)
                            currency_key = field_metadata.get("currencyField") or field_metadata.get("currency_field")
                            value = render_numeric_value(parsed_num, value, {
                                "cultureKey": resolve_numeric_culture_key(parsed_num, "html", config["locale"]),
                                "currencyCode": record.get(currency_key) if currency_key else None,
                            })
                    else:
                        from .export_ldml import (
                            cached_parse_ldml,
                            format_pattern_civil_value,
                            format_pattern_value,
                        )

                        parsed = cached_parse_ldml(field_metadata["pattern"], mapped)
                        if typ == "dateonly":
                            rendered = format_pattern_civil_value(value, parsed, config["locale"])
                        else:
                            rendered = format_pattern_value(
                                value, parsed, config["locale"], record, tz_key, default_timezone
                            )
                        if rendered is not None:
                            value = rendered
                elif typ == "date":
                    value = format_html_date(value, config["locale"], tz, default_timezone, False)
                elif typ == "datetime":
                    value = format_html_date(value, config["locale"], tz, default_timezone, True)
                elif typ == "dateonly":
                    # Civil date in fixed UTC — the locale rendering can never
                    # shift the day across a zone boundary.
                    if value not in (None, ""):
                        value = format_html_date(value, config["locale"], "UTC", "UTC", False)
                elif typ == "boolean":
                    # Canonical lowercase true/false — ratified F1-a, never
                    # localized. Explicit form: python str(bool) would diverge.
                    if value is not None:
                        value = "true" if value in (True, "true") else "false"
                elif typ == "number":
                    scale = field_metadata.get("precision") if isinstance(field_metadata.get("precision"), int) else None
                    value = format_html_number(value, config["locale"], display_decimal_cap(scale))
                elif typ == "currency":
                    currency_code = record.get(field_metadata.get("currencyField") or field_metadata.get("currency_field")) or "EUR"
                    scale = field_metadata.get("precision") if isinstance(field_metadata.get("precision"), int) else None
                    value = format_html_currency(
                        value, config["locale"], currency_code,
                        currency_decimal_width(currency_code, scale),
                    )
                elif typ == "percentage":
                    scale = field_metadata.get("precision") if isinstance(field_metadata.get("precision"), int) else None
                    value = format_html_percentage(value, config["locale"], display_decimal_cap(scale))
            formatted[mapped] = value
        records.append(formatted)
    html = render_handlebars_subset(processed, {"data": records, **translations}, records)
    output_stream.write(html)
    output_stream.end()


def _sanitize_sheet_name(plural: str) -> str:
    return re.sub(r"[\\/\?:\[\]*]", "", plural)[:31]


def _column_letter(num: int) -> str:
    letters = ""
    while num > 0:
        rem = (num - 1) % 26
        letters = chr(65 + rem) + letters
        num = (num - 1) // 26
    return letters


async def export_xlsx(template_path: str, output_stream: Any, config: dict[str, Any]) -> None:
    translations = {**load_translations(config["locale"]), **config.get("translations", {})}
    workbook = load_workbook(template_path)
    if not workbook.worksheets:
        raise RuntimeError("Template must have at least one worksheet")
    sheet = workbook.worksheets[0]
    sheet.title = _sanitize_sheet_name(config["entity"]["plural"])

    table_config = None
    try:
        existing = list(sheet.tables.values())
        if existing:
            table = existing[0]
            table_config = {
                "name": table.name,
                "display_name": table.displayName,
                "style": table.tableStyleInfo.name if table.tableStyleInfo else None,
                "show_row_stripes": table.tableStyleInfo.showRowStripes if table.tableStyleInfo else True,
                "show_column_stripes": table.tableStyleInfo.showColumnStripes if table.tableStyleInfo else False,
            }
            del sheet.tables[table.name]
    except Exception:
        table_config = None

    data_start_row = -1
    col_mapping: dict[int, str] = {}
    for row in sheet.iter_rows():
        is_data_row = False
        for cell in row:
            raw = "" if cell.value is None else str(cell.value)
            if raw.startswith("{#"):
                is_data_row = True
                col_mapping[cell.column] = raw.replace("{#", "").replace("}", "")
                cell.value = ""
            elif raw.startswith("{?"):
                key = raw.replace("{?", "").replace("}", "")
                cell.value = resolve_translation(key, config.get("field_mapping", {}), translations)
        if is_data_row:
            data_start_row = row[0].row
    if data_start_row == -1:
        raise RuntimeError("Invalid template: no vertical loop tag {#field} found")

    sorted_cols = sorted(col_mapping)
    table_columns = []
    for col in sorted_cols:
        raw_name = sheet.cell(row=data_start_row - 1, column=col).value
        table_columns.append(str(raw_name) if raw_name not in (None, "") else f"Column{col}")

    row_count = data_start_row
    first_record = True
    async for record in _aiter_data(config["data"]):
        row_data = []
        for col_number in sorted_cols:
            mapped = resolve_field_name(col_mapping[col_number], config.get("field_mapping", {}))
            value = _prepare_typed_value(record, mapped, config.get("metadata", {}), config.get("default_timezone", "Europe/Rome"))
            row_data.append(value if value is not None else "")

        target_row = data_start_row if first_record else row_count + 1
        fields_meta = (config.get("metadata", {}) or {}).get("fields") or {}
        for idx, value in enumerate(row_data, start=1):
            cell = sheet.cell(row=target_row, column=idx)
            cell.value = value
            cell.number_format = "General"
            col_key = sorted_cols[idx - 1]
            mapped = resolve_field_name(col_mapping[col_key], config.get("field_mapping", {}))
            cell_meta = fields_meta.get(mapped) or {}
            typ = cell_meta.get("type")
            scale = cell_meta.get("precision") if isinstance(cell_meta.get("precision"), int) else None
            if typ in ("date", "dateonly"):
                # Dev pattern wins (Fase 3a): LDML converts to numFmt with
                # culture pinning — byte-mirror of the reference branches.
                if cell_meta.get("pattern"):
                    from .export_ldml import cached_parse_ldml, ldml_to_excel_numfmt

                    cell.number_format = ldml_to_excel_numfmt(
                        cached_parse_ldml(cell_meta["pattern"], mapped), config["locale"]
                    )
                else:
                    cell.number_format = get_excel_date_pattern(config["locale"])
            elif typ == "datetime":
                if cell_meta.get("pattern"):
                    from .export_ldml import cached_parse_ldml, ldml_to_excel_numfmt

                    cell.number_format = ldml_to_excel_numfmt(
                        cached_parse_ldml(cell_meta["pattern"], mapped), config["locale"]
                    )
                else:
                    cell.number_format = get_excel_datetime_pattern(config["locale"])
            elif typ == "number":
                if cell_meta.get("pattern"):
                    from .export_numeric import cached_parse_numeric, numeric_to_excel_numfmt, resolve_numeric_culture_key

                    parsed_num = cached_parse_numeric(cell_meta["pattern"], mapped)
                    cell.number_format = numeric_to_excel_numfmt(
                        parsed_num, resolve_numeric_culture_key(parsed_num, "xlsx", config["locale"]), None
                    )
                else:
                    cell.number_format = get_excel_number_pattern(display_decimal_cap(scale))
            elif typ == "currency":
                currency_code = record.get(cell_meta.get("currencyField") or cell_meta.get("currency_field")) or "EUR"
                if cell_meta.get("pattern"):
                    from .export_numeric import cached_parse_numeric, numeric_to_excel_numfmt, resolve_numeric_culture_key

                    parsed_num = cached_parse_numeric(cell_meta["pattern"], mapped)
                    cell.number_format = numeric_to_excel_numfmt(
                        parsed_num, resolve_numeric_culture_key(parsed_num, "xlsx", config["locale"]), currency_code
                    )
                else:
                    cell.number_format = get_excel_currency_pattern(
                        config["locale"], currency_code, currency_decimal_width(currency_code, scale)
                    )
            elif typ == "percentage":
                if cell_meta.get("pattern"):
                    from .export_numeric import cached_parse_numeric, numeric_to_excel_numfmt, resolve_numeric_culture_key

                    parsed_num = cached_parse_numeric(cell_meta["pattern"], mapped)
                    cell.number_format = numeric_to_excel_numfmt(
                        parsed_num, resolve_numeric_culture_key(parsed_num, "xlsx", config["locale"]), None
                    )
                else:
                    cell.number_format = get_excel_percentage_pattern(display_decimal_cap(scale))
            elif isinstance(value, datetime):
                # untyped datetime fallback — observably the reference
                # default when no metadata drives the format.
                cell.number_format = "mm-dd-yy"
        if first_record:
            first_record = False
        else:
            row_count += 1

    actual_last_row = data_start_row - 1 if first_record else row_count
    if table_config and table_columns and actual_last_row >= data_start_row:
        max_col = max(sorted_cols)
        header_row = data_start_row - 1
        ref = f"A{header_row}:{_column_letter(max_col)}{actual_last_row}"
        table = Table(displayName=table_config.get("display_name") or table_config.get("name") or "ExportTable", ref=ref)
        table.name = table_config.get("name") or table.name
        table.headerRowCount = 1
        table.totalsRowShown = False
        table.autoFilter = AutoFilter(ref=ref)
        table.tableColumns = [TableColumn(id=i + 1, name=name) for i, name in enumerate(table_columns)]
        table.tableStyleInfo = TableStyleInfo(
            name=table_config.get("style") or "TableStyleMedium9",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=table_config.get("show_row_stripes") is not False,
            showColumnStripes=table_config.get("show_column_stripes") is True,
        )
        sheet.add_table(table)

    buf = BytesIO()
    workbook.save(buf)
    payload = buf.getvalue()
    # openpyxl writes table relationship targets in the legal absolute form
    # (/xl/tables/tableN.xml). ExcelJS — the reference ecosystem reader —
    # resolves only the relative ../tables/tableN.xml form when rehydrating
    # worksheet table parts. Normalize that single relationship representation;
    # the OOXML part content and user-visible workbook semantics are unchanged.
    if table_config:
        source = BytesIO(payload)
        rewritten = BytesIO()
        with ZipFile(source, "r") as zin, ZipFile(rewritten, "w", ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "xl/worksheets/_rels/sheet1.xml.rels":
                    data = data.replace(b'Target="/xl/tables/', b'Target="../tables/')
                zout.writestr(info, data)
        payload = rewritten.getvalue()
    output_stream.write(payload)
    output_stream.end()


async def export_data_with_template_to_stream(template_path: str, output_stream: Any, file_type: str, config: dict[str, Any]) -> None:
    if file_type == "html":
        await export_html(template_path, output_stream, config)
    elif file_type == "xlsx":
        await export_xlsx(template_path, output_stream, config)
    else:
        await export_csv(template_path, output_stream, config)
