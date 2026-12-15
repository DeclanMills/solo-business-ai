"""Generic multi-sheet spreadsheet builder (Milestone 9).

Business-type-agnostic: trackers, planners, calculators and templates for any
niche (digital products), content calendars and affiliate link trackers
(content/affiliate), pricing calculators and import templates (micro-SaaS),
and client/project trackers (services).

Context::

    {
      "title": "...", "description": "...", "currency": "GBP",
      "sheets": [{
        "name": "Clients",
        "columns": [{"header": "Name", "type": "text"},
                    {"header": "Rate", "type": "currency"},
                    {"header": "Hours", "type": "number"},
                    {"header": "Total", "type": "formula", "formula": "=B{row}*C{row}"}],
        "rows": [["Acme", 50, 3], ...],          # optional example rows
        "blank_rows": 50,                        # empty formatted rows to fill in
        "totals": true                           # SUM row for number/currency/formula columns
      }]
    }

Safety: text cells starting with ``= + - @`` are stored as plain text (never
formulas), so agent-supplied data cannot inject formulas. Formulas only come
from ``formula`` column templates, which may reference same-row cells only.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO
import re
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from app.deliverables.common import (
    DeliverableSpecError,
    QAReport,
    clean_str,
    find_placeholders,
    slugify,
)
from app.deliverables.registry import GeneratedFile

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
COLUMN_TYPES = ("text", "number", "currency", "percent", "date", "formula", "choice")
MAX_SHEETS = 10
MAX_COLUMNS = 30
MAX_ROWS = 500
MAX_BLANK_ROWS = 1000
_SHEET_NAME_BAD = re.compile(r"[\[\]\*\?/\\:]")
# Formula templates may only use same-row refs like B{row}, arithmetic, and a small function allow-list.
_FORMULA_ALLOWED = re.compile(r"^=[A-Z0-9#\s\+\-\*/\(\),\.\"<>=&%]*$")
_FORMULA_FUNCS = {"SUM", "IF", "ROUND", "MIN", "MAX", "AVERAGE", "AND", "OR", "IFERROR", "ABS"}
_CURRENCY_FORMATS = {
    "GBP": '"£"#,##0.00',
    "USD": '"$"#,##0.00',
    "EUR": '"€"#,##0.00',
}
_HEADER_FILL = PatternFill("solid", fgColor="182742")
_TOTAL_FILL = PatternFill("solid", fgColor="E8EEF6")


class SpreadsheetSpecError(DeliverableSpecError):
    pass


def _safe_sheet_name(name: str, used: set[str]) -> str:
    base = _SHEET_NAME_BAD.sub(" ", name).strip()[:28] or "Sheet"
    candidate, n = base, 2
    while candidate.lower() in used or candidate.lower() == "about":
        candidate = f"{base[:25]} {n}"
        n += 1
    used.add(candidate.lower())
    return candidate


def _valid_formula(template: str) -> bool:
    if "{row}" not in template:
        return False
    marked = template.replace("{row}", "#")
    if not _FORMULA_ALLOWED.match(marked):
        return False
    funcs = set(re.findall(r"([A-Z]+)\(", marked))
    if not funcs <= _FORMULA_FUNCS:
        return False
    # Every cell reference must be a same-row placeholder (e.g. B{row}).
    stripped = re.sub(r'"[^"]*"', "", marked)
    stripped = re.sub(r"\b[A-Z]{1,2}#", "", stripped)
    stripped = re.sub(r"\b(" + "|".join(_FORMULA_FUNCS) + r")\(", "(", stripped)
    return "#" not in stripped and not re.search(r"[A-Z]", stripped[1:])


def normalise_spreadsheet_context(context: dict[str, Any]) -> dict[str, Any]:
    title = clean_str(context.get("title"), 120) or "Untitled Spreadsheet"
    currency = clean_str(context.get("currency"), 3).upper() or "GBP"
    raw_sheets = context.get("sheets")
    if not isinstance(raw_sheets, list) or not raw_sheets:
        raise SpreadsheetSpecError("At least one sheet with columns is required.")
    used: set[str] = set()
    sheets: list[dict[str, Any]] = []
    for raw in raw_sheets[:MAX_SHEETS]:
        if not isinstance(raw, dict):
            continue
        cols: list[dict[str, Any]] = []
        for c in (raw.get("columns") or [])[:MAX_COLUMNS]:
            if not isinstance(c, dict):
                continue
            header = clean_str(c.get("header"), 60)
            ctype = clean_str(c.get("type"), 12).lower() or "text"
            if not header:
                continue
            if ctype not in COLUMN_TYPES:
                ctype = "text"
            col: dict[str, Any] = {"header": header, "type": ctype}
            if ctype == "formula":
                tmpl = clean_str(c.get("formula"), 300).upper().replace("{ROW}", "{row}")
                if not _valid_formula(tmpl):
                    raise SpreadsheetSpecError(
                        f"Formula for column '{header}' is not allowed: use same-row refs like =B{{row}}*C{{row}}."
                    )
                col["formula"] = tmpl
            if ctype == "choice":
                options = [clean_str(o, 40) for o in (c.get("options") or []) if clean_str(o, 40)]
                col["options"] = options[:20]
            cols.append(col)
        if not cols:
            continue
        rows = []
        for r in (raw.get("rows") or [])[:MAX_ROWS]:
            if isinstance(r, list):
                rows.append(r[: len(cols)])
        blank = raw.get("blank_rows", 50)
        try:
            blank = max(0, min(MAX_BLANK_ROWS, int(blank)))
        except (TypeError, ValueError):
            blank = 50
        sheets.append(
            {
                "name": _safe_sheet_name(clean_str(raw.get("name"), 60), used),
                "columns": cols,
                "rows": rows,
                "blank_rows": blank,
                "totals": bool(raw.get("totals", False)),
            }
        )
    if not sheets:
        raise SpreadsheetSpecError("At least one sheet with columns is required.")
    return {
        "title": title,
        "description": clean_str(context.get("description"), 1500),
        "currency": currency,
        "sheets": sheets,
    }


def _coerce(value: Any, ctype: str) -> Any:
    if value is None or value == "":
        return None
    if ctype in ("number", "currency", "percent"):
        try:
            return float(Decimal(str(value)))
        except (InvalidOperation, ValueError):
            return None
    if ctype == "date":
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None
    text = str(value)[:1000]
    return text


def _number_format(ctype: str, currency: str) -> str | None:
    return {
        "currency": _CURRENCY_FORMATS.get(currency, f'"{currency} "#,##0.00'),
        "number": "#,##0.00",
        "percent": "0.0%",
        "date": "yyyy-mm-dd",
        "formula": "#,##0.00",
    }.get(ctype)


def build_workbook(data: dict[str, Any], *, include_examples: bool) -> bytes:
    wb = Workbook()
    about = wb.active
    about.title = "About"
    about["A1"] = data["title"]
    about["A1"].font = Font(size=16, bold=True)
    about["A3"] = data["description"] or "How to use: fill in the rows on each sheet. Totals update automatically."
    about["A3"].alignment = Alignment(wrap_text=True, vertical="top")
    about.column_dimensions["A"].width = 100
    for i, sheet in enumerate(data["sheets"], start=5):
        about.cell(row=i, column=1, value=f"Sheet: {sheet['name']}")
    about.cell(row=6 + len(data["sheets"]), column=1, value=f"Currency: {data['currency']}")

    for sheet in data["sheets"]:
        ws = wb.create_sheet(sheet["name"])
        cols = sheet["columns"]
        for ci, col in enumerate(cols, start=1):
            cell = ws.cell(row=1, column=ci, value=col["header"])
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = _HEADER_FILL
            ws.column_dimensions[get_column_letter(ci)].width = max(12, min(40, len(col["header"]) + 6))
        examples = sheet["rows"] if include_examples else []
        n_rows = len(examples) + sheet["blank_rows"]
        n_rows = max(n_rows, 1)
        last_row = 1 + n_rows
        for ri in range(2, last_row + 1):
            src = examples[ri - 2] if ri - 2 < len(examples) else []
            for ci, col in enumerate(cols, start=1):
                cell = ws.cell(row=ri, column=ci)
                if col["type"] == "formula":
                    cell.value = col["formula"].replace("{row}", str(ri))
                elif ci - 1 < len(src):
                    value = _coerce(src[ci - 1], col["type"])
                    cell.value = value
                    if isinstance(value, str):
                        cell.data_type = "s"  # never interpreted as a formula
                fmt = _number_format(col["type"], data["currency"])
                if fmt:
                    cell.number_format = fmt
        for ci, col in enumerate(cols, start=1):
            if col["type"] == "choice" and col.get("options"):
                letter = get_column_letter(ci)
                formula = '"' + ",".join(o.replace(",", " ").replace('"', "") for o in col["options"]) + '"'
                if len(formula) <= 255:
                    dv = DataValidation(type="list", formula1=formula, allow_blank=True)
                    ws.add_data_validation(dv)
                    dv.add(f"{letter}2:{letter}{last_row}")
        if sheet["totals"]:
            total_row = last_row + 1
            ws.cell(row=total_row, column=1, value="Total").font = Font(bold=True)
            for ci, col in enumerate(cols, start=1):
                cell = ws.cell(row=total_row, column=ci)
                cell.fill = _TOTAL_FILL
                if col["type"] in ("number", "currency", "formula") and ci > 1:
                    letter = get_column_letter(ci)
                    cell.value = f"=SUM({letter}2:{letter}{last_row})"
                    cell.font = Font(bold=True)
                    fmt = _number_format(col["type"], data["currency"])
                    if fmt:
                        cell.number_format = fmt
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{last_row}"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def validate_spreadsheet_bytes(content: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    qa = QAReport()
    try:
        wb = load_workbook(BytesIO(content))
    except Exception as exc:  # noqa: BLE001
        qa.add("opens", False, f"Workbook failed to open: {exc}")
        return qa.result()
    qa.add("opens", True, "Workbook opens with openpyxl.")
    qa.add("about_sheet", "About" in wb.sheetnames, "Instructions sheet present.")
    for sheet in spec.get("sheets", []):
        name = sheet["name"]
        if name not in wb.sheetnames:
            qa.add(f"sheet:{name}", False, "Sheet missing.")
            continue
        ws = wb[name]
        headers = [ws.cell(row=1, column=i + 1).value for i in range(len(sheet["columns"]))]
        expected = [c["header"] for c in sheet["columns"]]
        qa.add(f"headers:{name}", headers == expected, "Header row matches the specification.")
        injected = []
        bad_formula = []
        for ci, col in enumerate(sheet["columns"], start=1):
            for row in ws.iter_rows(min_row=2, min_col=ci, max_col=ci):
                cell = row[0]
                v = cell.value
                # Text such as "=1+1" stored as a string cell (data_type "s") is inert.
                is_formula = cell.data_type == "f"
                is_total = ws.cell(row=cell.row, column=1).value == "Total"
                if is_formula and col["type"] != "formula" and not is_total:
                    injected.append(cell.coordinate)
                if is_formula and col["type"] == "formula" and not is_total:
                    expected_f = col["formula"].replace("{row}", str(cell.row))
                    if v != expected_f:
                        bad_formula.append(cell.coordinate)
        qa.add(f"no_formula_injection:{name}", not injected, "Data cells contain no formulas." if not injected else f"Unexpected formulas: {injected[:5]}")
        qa.add(f"formulas_consistent:{name}", not bad_formula, "Formula columns are consistent." if not bad_formula else f"Inconsistent: {bad_formula[:5]}")
        qa.add(f"frozen_header:{name}", ws.freeze_panes == "A2", "Header row frozen.")
        text = " ".join(str(c.value) for r in ws.iter_rows() for c in r if isinstance(c.value, str))
        placeholders = find_placeholders(text)
        qa.add(f"no_placeholders:{name}", not placeholders, "No placeholder text." if not placeholders else f"Found: {placeholders}")
    qa.manual = [
        "Open in Microsoft Excel, Google Sheets and LibreOffice to confirm formulas recalculate.",
    ]
    return qa.result()


class SpreadsheetBuilderGenerator:
    key = "spreadsheet_builder"
    label = "Multi-sheet Spreadsheet (generic)"
    description = (
        "Builds any multi-sheet .xlsx template from a column specification: trackers, planners, "
        "calculators, content calendars, import templates. Blank and worked-example variants."
    )

    def generate(self, context: dict[str, Any]) -> list[GeneratedFile]:
        data = normalise_spreadsheet_context(context)
        slug = slugify(data["title"])
        meta = {"spec": data}
        files = [
            GeneratedFile(
                variant="blank",
                title=f"{data['title']} (Blank)",
                file_name=f"{slug}_blank.xlsx",
                mime_type=XLSX_MIME,
                content_bytes=build_workbook(data, include_examples=False),
                metadata=meta,
            )
        ]
        if any(s["rows"] for s in data["sheets"]):
            files.append(
                GeneratedFile(
                    variant="worked_example",
                    title=f"{data['title']} (Worked Example)",
                    file_name=f"{slug}_worked_example.xlsx",
                    mime_type=XLSX_MIME,
                    content_bytes=build_workbook(data, include_examples=True),
                    metadata=meta,
                )
            )
        return files

    def validate(self, generated: GeneratedFile) -> dict[str, Any]:
        return validate_spreadsheet_bytes(generated.content_bytes, generated.metadata.get("spec") or {})
